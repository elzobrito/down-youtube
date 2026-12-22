"""Tests for long-audio chunking (anti-hallucination) in Whisper transcription."""

import wave
from array import array
from pathlib import Path

import pytest

from core.audio import AudioProcessor
from core.transcriber import Transcriber
from core.transcriber import (
    DEFAULT_CHUNK_OVERLAP_SECONDS,
    DEFAULT_CHUNK_SECONDS,
    DEFAULT_LONG_AUDIO_THRESHOLD_SECONDS,
)
from core.worker import TranscriberWorker


def _write_silent_wav(path, duration_sec, sample_rate=16000):
    path = Path(path)
    nframes = int(sample_rate * duration_sec)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * nframes)
    return path


def test_should_chunk_threshold_boundary():
    assert AudioProcessor.should_chunk_duration(3600, 3600) is False
    assert AudioProcessor.should_chunk_duration(3600.1, 3600) is True
    assert AudioProcessor.should_chunk_duration(7200, 3600) is True
    assert AudioProcessor.should_chunk_duration(None, 3600) is False
    assert AudioProcessor.should_chunk_duration(100, 3600) is False
    assert DEFAULT_LONG_AUDIO_THRESHOLD_SECONDS == 600
    assert DEFAULT_CHUNK_SECONDS == 300
    assert DEFAULT_CHUNK_OVERLAP_SECONDS == 5


def test_compute_chunk_ranges_covers_duration():
    ranges = AudioProcessor.compute_chunk_ranges(3660, 1800)
    assert ranges == [(0.0, 1800.0), (1800.0, 1800.0), (3600.0, 60.0)]

    ranges_exact = AudioProcessor.compute_chunk_ranges(3600, 1800)
    assert ranges_exact == [(0.0, 1800.0), (1800.0, 1800.0)]

    assert AudioProcessor.compute_chunk_ranges(0, 1800) == []
    assert AudioProcessor.compute_chunk_ranges(100, 0) == []


def test_split_wav_into_chunks_and_cleanup(tmp_path):
    wav = _write_silent_wav(tmp_path / "long.wav", duration_sec=5.0)
    processor = AudioProcessor()
    chunks = processor.split_wav_into_chunks(
        str(wav), chunk_seconds=2.0, output_dir=tmp_path / "parts", prefix="p"
    )
    assert len(chunks) == 3
    assert abs(chunks[0]["start"] - 0.0) < 1e-6
    assert abs(chunks[1]["start"] - 2.0) < 1e-6
    assert abs(chunks[2]["length"] - 1.0) < 1e-3
    for item in chunks:
        assert Path(item["path"]).exists()
        assert abs(processor.get_wav_duration(item["path"]) - item["length"]) < 0.05

    # Simulate whisper side-outputs
    side = Path(chunks[0]["path"] + ".txt")
    side.write_text("hello", encoding="utf-8")
    AudioProcessor.cleanup_chunk_artifacts([c["path"] for c in chunks])
    for item in chunks:
        assert not Path(item["path"]).exists()
    assert not side.exists()


def test_split_chunks_include_overlap_and_owned_timeline(tmp_path):
    wav = _write_silent_wav(tmp_path / "overlap.wav", duration_sec=5.0)
    chunks = AudioProcessor().split_wav_into_chunks(
        str(wav),
        chunk_seconds=2.0,
        overlap_seconds=0.5,
        output_dir=tmp_path / "parts",
    )
    assert [(c["owned_start"], c["owned_end"]) for c in chunks] == [
        (0.0, 2.0),
        (2.0, 4.0),
        (4.0, 5.0),
    ]
    assert chunks[0]["start"] == pytest.approx(0.0)
    assert chunks[1]["start"] == pytest.approx(1.5)
    assert chunks[2]["start"] == pytest.approx(3.5)
    assert chunks[1]["length"] == pytest.approx(2.5)


def test_silence_aware_cut_moves_boundary_backwards(tmp_path):
    rate = 16000
    samples = array("h")
    for index in range(rate * 4):
        second = index / rate
        samples.append(0 if 1.45 <= second <= 1.70 else 9000)
    wav = tmp_path / "silence-boundary.wav"
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())

    chunks = AudioProcessor().split_wav_into_chunks(
        str(wav),
        chunk_seconds=2.0,
        overlap_seconds=0.25,
        prefer_silence=True,
        silence_search_seconds=1.0,
        output_dir=tmp_path / "parts",
    )
    assert 1.45 <= chunks[0]["owned_end"] <= 1.70
    assert chunks[1]["start"] == pytest.approx(
        chunks[0]["owned_end"] - 0.25, abs=0.02
    )


def test_shift_srt_offsets_timestamps():
    srt = (
        "1\n"
        "00:00:01,000 --> 00:00:02,500\n"
        "hello\n"
        "\n"
        "2\n"
        "00:00:03,000 --> 00:00:04,000\n"
        "world\n"
    )
    shifted = Transcriber._shift_srt_content(srt, 1800.0)
    assert "00:30:01,000 --> 00:30:02,500" in shifted
    assert "00:30:03,000 --> 00:30:04,000" in shifted
    segs = Transcriber._parse_srt(shifted)
    assert segs[0]["start"] == pytest.approx(1801.0)
    assert segs[0]["end"] == pytest.approx(1802.5)


def test_renumber_srt_blocks_continues_index():
    srt = "1\n00:00:00,000 --> 00:00:01,000\nA\n\n2\n00:00:01,000 --> 00:00:02,000\nB\n"
    blocks, next_idx = Transcriber._renumber_srt_blocks(srt, start_index=10)
    assert next_idx == 12
    assert blocks[0].startswith("10\n")
    assert blocks[1].startswith("11\n")


def test_transcribe_short_audio_does_not_split(monkeypatch, tmp_path):
    wav = _write_silent_wav(tmp_path / "short.wav", duration_sec=2.0)
    calls = []

    def fake_single(self, audio_path, output_dir=None, duration=None, set_segments=True):
        calls.append({"path": audio_path, "duration": duration})
        out = Path(str(audio_path) + ".txt")
        out.write_text("ok", encoding="utf-8")
        Path(str(audio_path) + ".srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nok\n", encoding="utf-8"
        )
        return str(out)

    monkeypatch.setattr(Transcriber, "_transcribe_single", fake_single)
    split_calls = []

    def boom(*args, **kwargs):
        split_calls.append(True)
        raise AssertionError("split should not run for short audio")

    monkeypatch.setattr(AudioProcessor, "split_wav_into_chunks", boom)

    t = Transcriber(
        long_audio_threshold_seconds=3600,
        chunk_seconds=1800,
        chunk_overlap_seconds=0,
    )
    result = t.transcribe(str(wav), output_dir=str(tmp_path), duration=2.0)
    assert result is not None
    assert len(calls) == 1
    assert split_calls == []


def test_transcribe_long_audio_splits_merges_and_cleans(monkeypatch, tmp_path):
    # 5s audio with threshold 3s and chunk 2s -> 3 chunks
    wav = _write_silent_wav(tmp_path / "long.wav", duration_sec=5.0)
    single_calls = []

    def fake_single(self, audio_path, output_dir=None, duration=None, set_segments=True):
        single_calls.append(Path(audio_path).name)
        # Whisper-style names: file.wav.txt / file.wav.srt
        txt = Path(str(audio_path) + ".txt")
        srt = Path(str(audio_path) + ".srt")
        # Encode chunk index in text for merge verification
        name = Path(audio_path).stem
        idx = name.split("_")[-1] if "_" in name else "0"
        txt.write_text(f"part-{idx}", encoding="utf-8")
        srt.write_text(
            f"1\n00:00:00,100 --> 00:00:00,900\npart-{idx}\n",
            encoding="utf-8",
        )
        return str(txt)

    monkeypatch.setattr(Transcriber, "_transcribe_single", fake_single)

    progress_events = []
    t = Transcriber(
        long_audio_threshold_seconds=3,
        chunk_seconds=2,
        chunk_overlap_seconds=0,
        prefer_silence_chunks=False,
        progress_callback=lambda d: progress_events.append(d),
    )
    result = t.transcribe(str(wav), output_dir=str(tmp_path), duration=5.0)
    assert result is not None
    assert len(single_calls) == 3

    final_txt = Path(result)
    assert final_txt.exists()
    body = final_txt.read_text(encoding="utf-8")
    assert "part-000" in body
    assert "part-001" in body
    assert "part-002" in body

    final_srt = Path(str(wav) + ".srt")
    if not final_srt.exists():
        # may be written next to result
        final_srt = final_txt.with_suffix(".srt") if final_txt.name.endswith(".txt") else Path(str(final_txt)[:-4] + ".srt")
        if str(result).endswith(".txt"):
            final_srt = Path(str(result)[:-4] + ".srt")
    assert final_srt.exists(), f"missing srt near {result}"
    srt_text = final_srt.read_text(encoding="utf-8")
    # second chunk starts at ~2s
    assert "00:00:02," in srt_text or "00:00:02." in srt_text
    # third chunk starts at ~4s
    assert "00:00:04," in srt_text or "00:00:04." in srt_text

    segs = t.last_segments
    assert segs and len(segs) >= 3
    assert segs[0]["start"] == pytest.approx(0.1, abs=0.05)
    assert segs[1]["start"] == pytest.approx(2.1, abs=0.05)
    assert segs[2]["start"] == pytest.approx(4.1, abs=0.05)

    # temp chunk dir/files must be cleaned
    leftovers = list(tmp_path.glob("**/long_part_*.wav"))
    assert leftovers == []
    assert any(isinstance(e, dict) and e.get("percent") == 100 for e in progress_events)


def test_chunk_progress_wrapper_does_not_recurse(monkeypatch, tmp_path):
    """Regression: wrapping progress via self._progress caused RecursionError."""
    wav = _write_silent_wav(tmp_path / "long.wav", duration_sec=5.0)
    progress_events = []

    def outer_progress(data):
        progress_events.append(data)
        # If recursion happens, this blows the stack before we finish.
        assert len(progress_events) < 500

    def fake_single(self, audio_path, output_dir=None, duration=None, set_segments=True):
        # Simulate whisper progress callbacks during a chunk.
        self._progress({"stage": "transcription", "percent": 10, "elapsed": "00:01"})
        self._progress({"stage": "transcription", "percent": 50, "elapsed": "00:02"})
        self._progress("Transcrevendo...")
        out = Path(str(audio_path) + ".txt")
        out.write_text("ok", encoding="utf-8")
        Path(str(audio_path) + ".srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nok\n", encoding="utf-8"
        )
        return str(out)

    monkeypatch.setattr(Transcriber, "_transcribe_single", fake_single)
    t = Transcriber(
        long_audio_threshold_seconds=3,
        chunk_seconds=2,
        chunk_overlap_seconds=0,
        progress_callback=outer_progress,
    )
    result = t.transcribe(str(wav), output_dir=str(tmp_path), duration=5.0)
    assert result is not None
    assert t.last_error is None
    # Outer callback received both dict progress and string messages without recursion
    assert any(isinstance(e, dict) and e.get("percent") is not None for e in progress_events)
    assert any(isinstance(e, str) for e in progress_events)


def test_transcribe_chunked_respects_cancel(monkeypatch, tmp_path):
    wav = _write_silent_wav(tmp_path / "long.wav", duration_sec=5.0)
    cancelled = {"n": 0}

    def cancel():
        cancelled["n"] += 1
        # cancel after first progress / early in chunked
        return cancelled["n"] > 1

    def fake_single(self, audio_path, output_dir=None, duration=None, set_segments=True):
        out = Path(str(audio_path) + ".txt")
        out.write_text("x", encoding="utf-8")
        Path(str(audio_path) + ".srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nx\n", encoding="utf-8"
        )
        return str(out)

    monkeypatch.setattr(Transcriber, "_transcribe_single", fake_single)
    t = Transcriber(
        long_audio_threshold_seconds=3,
        chunk_seconds=2,
        chunk_overlap_seconds=0,
        cancel_check_callback=cancel,
    )
    result = t.transcribe(str(wav), output_dir=str(tmp_path), duration=5.0)
    assert result is None
    assert t.last_error == "Processamento cancelado"
    assert list(tmp_path.glob("**/long_part_*.wav")) == []


def test_timestamp_merge_drops_overlap_duplicate():
    transcriber = Transcriber(chunk_overlap_seconds=5)
    existing = [{"start": 294.0, "end": 300.0, "text": "frase da fronteira"}]
    incoming = [
        {"start": 296.0, "end": 301.0, "text": "frase da fronteira"},
        {"start": 301.0, "end": 304.0, "text": "conteúdo novo"},
    ]
    merged = transcriber._merge_timestamped_segments(
        existing, incoming, owned_start=300.0
    )
    assert [segment["text"] for segment in merged] == [
        "frase da fronteira",
        "conteúdo novo",
    ]


def test_timestamp_merge_caps_exact_consecutive_loop_at_two():
    transcriber = Transcriber(chunk_overlap_seconds=5)
    incoming = [
        {"start": index * 2.0, "end": index * 2.0 + 2.0, "text": "loop exato"}
        for index in range(20)
    ]
    merged = transcriber._merge_timestamped_segments(
        [], incoming, owned_start=0.0
    )
    assert len(merged) == 2
    assert transcriber.last_suppressed_repeat_segments == 18


def test_text_fallback_drops_word_overlap():
    merged = Transcriber._merge_text_overlap(
        "um dois três quatro",
        "três quatro cinco seis",
    )
    assert merged == "um dois três quatro\ncinco seis"


def test_whisper_hardening_options_are_added_when_supported(monkeypatch, tmp_path):
    wav = _write_silent_wav(tmp_path / "short.wav", duration_sec=1.0)
    vad_model = tmp_path / "vad.bin"
    vad_model.write_bytes(b"vad")
    captured = {}

    class FakeProcess:
        def poll(self):
            return 0

        def wait(self):
            return 0

        def terminate(self):
            return None

    def fake_popen(command, **kwargs):
        captured["command"] = command
        Path(str(wav) + ".txt").write_text("ok", encoding="utf-8")
        Path(str(wav) + ".srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nok\n",
            encoding="utf-8",
        )
        return FakeProcess()

    monkeypatch.setattr("core.transcriber.subprocess.Popen", fake_popen)
    monkeypatch.setattr(Transcriber, "_cli_supports_option", lambda self, option: True)
    transcriber = Transcriber(
        max_context=0,
        suppress_nst=True,
        vad_enabled=True,
        vad_model_path=str(vad_model),
    )
    result = transcriber._transcribe_single(str(wav), str(tmp_path), duration=1.0)
    assert result
    command = captured["command"]
    assert ["--max-context", "0"] == command[
        command.index("--max-context") : command.index("--max-context") + 2
    ]
    assert "--suppress-nst" in command
    assert "--vad" in command
    assert ["--vad-model", str(vad_model)] == command[
        command.index("--vad-model") : command.index("--vad-model") + 2
    ]


def test_vad_model_auto_discovery_prefers_production_name(tmp_path):
    whisper_model = tmp_path / "ggml-small.bin"
    whisper_model.write_bytes(b"whisper")
    test_vad = tmp_path / "for-tests-silero-v6.2.0-ggml.bin"
    test_vad.write_bytes(b"test")
    production_vad = tmp_path / "ggml-silero-v6.2.0.bin"
    production_vad.write_bytes(b"production")
    assert TranscriberWorker._resolve_vad_model(
        "", whisper_model=str(whisper_model)
    ) == str(production_vad.resolve())


def test_vad_model_auto_discovery_honors_configured_path(tmp_path):
    configured = tmp_path / "custom-vad.bin"
    configured.write_bytes(b"custom")
    assert TranscriberWorker._resolve_vad_model(
        str(configured), whisper_model=""
    ) == str(configured.resolve())


def test_worker_migrates_legacy_chunk_settings_without_name_error(monkeypatch):
    settings = {
        "whisper_long_audio_threshold_seconds": "3600",
        "whisper_chunk_seconds": "1800",
    }
    writes = {}

    monkeypatch.setattr("core.worker.get_setting", lambda key: settings.get(key))
    monkeypatch.setattr(
        "core.worker.set_setting",
        lambda key, value: writes.__setitem__(key, value),
    )
    worker = TranscriberWorker(lambda message: None, lambda progress: None, lambda: None)

    config = worker._get_current_config()

    assert config["whisper_long_audio_threshold_seconds"] == 600
    assert config["whisper_chunk_seconds"] == 300
    assert writes == {
        "whisper_long_audio_threshold_seconds": "600",
        "whisper_chunk_seconds": "300",
        "whisper_vad_enabled": "1",
        "whisper_max_context": "0",
        "whisper_suppress_nst": "1",
    }


@pytest.mark.parametrize("devices,expected", [
    (["CUDA0", "CUDA0", "CUDA0"], "CUDA0"),
    (["CUDA0", "CPU", "CUDA0"], "Misto"),
    (["CUDA0", None, "CUDA0"], "Indeterminado"),
])
def test_chunk_backend_summary_and_single_notice(monkeypatch, tmp_path, devices, expected):
    from types import SimpleNamespace

    wav = _write_silent_wav(tmp_path / "long.wav", duration_sec=5)
    events, logs = [], []
    backends = iter(devices)

    def single(self, audio_path, **kwargs):
        device = next(backends)
        self._record_backend(SimpleNamespace(backend=device, capable=True))
        self._progress({"stage": "transcription", "percent": 40, "backend": device,
                        "gpu_percent": 32, "gpu_memory_mib": 750})
        out = Path(str(audio_path) + ".txt")
        out.write_text("ok", encoding="utf-8")
        return str(out)

    monkeypatch.setattr(Transcriber, "_transcribe_single", single)
    tr = Transcriber(long_audio_threshold_seconds=3, chunk_seconds=2, chunk_overlap_seconds=0,
                     use_gpu=True, prefer_silence_chunks=False, logger=logs.append,
                     progress_callback=events.append)
    assert tr.transcribe(str(wav), duration=5)
    stages = [e for e in events if isinstance(e, dict) and e.get("stage") == "transcription"]
    assert len([e for e in stages if e.get("gpu_percent") == 32]) == 3
    assert sum("observado: CUDA0" in line for line in logs) == 1
    assert stages[-1]["backend"] == expected
    assert stages[-1].get("gpu_percent") is None
    assert not any("pid" in e for e in stages)


@pytest.mark.parametrize("failure_kind", ["timeout", "oserror", "nonzero_empty"])
def test_cli_help_failure_not_cached_and_recovers_on_next_call(monkeypatch, tmp_path, failure_kind):
    import io
    import subprocess

    cli_key = f"/fake/whisper-cli-{failure_kind}"
    Transcriber._cli_help_cache.pop(cli_key, None)
    calls = {"n": 0}
    logs = []
    vad_model = tmp_path / "vad.bin"
    vad_model.write_bytes(b"vad")

    class FakeHelpProc:
        pid = None

        def __init__(self, *, rc=0, out="", hang=False):
            self._rc = rc
            self._hang = hang
            self._killed = False
            self.stdout = io.StringIO(out)
            self.stderr = io.StringIO("")

        def poll(self):
            return None if (self._hang and not self._killed) else self._rc

        def wait(self, timeout=None):
            if self._hang and not self._killed:
                raise subprocess.TimeoutExpired(["whisper-cli", "-h"], timeout or 0.05)
            return self._rc

        def terminate(self):
            self._killed = True

        def kill(self):
            self._killed = True

    def fake_popen(cmd, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            if failure_kind == "timeout":
                return FakeHelpProc(rc=1, out="", hang=True)
            if failure_kind == "oserror":
                raise OSError("binary busy")
            return FakeHelpProc(rc=1, out="")
        return FakeHelpProc(
            rc=0,
            out="  -pp, --print-progress\n  -ng, --no-gpu\n  --vad\n  --vad-model FNAME\n",
        )

    monkeypatch.setattr("core.transcriber.subprocess.Popen", fake_popen)
    monkeypatch.setattr(Transcriber, "_cli_help_timeout", 0.05)

    t1 = Transcriber(
        cli_path=cli_key,
        use_gpu=False,
        vad_enabled=True,
        vad_model_path=str(vad_model),
        logger=logs.append,
    )
    assert t1._get_cli_help() == ""
    assert cli_key not in Transcriber._cli_help_cache
    assert t1._last_cli_help_error

    # Second call succeeds and caches options
    assert t1._cli_supports_option("--print-progress") is True
    assert t1._cli_supports_option("--no-gpu") is True
    assert t1._cli_supports_option("--vad") is True
    assert cli_key in Transcriber._cli_help_cache
    assert t1._last_cli_help_error is None
    assert calls["n"] == 2
    Transcriber._cli_help_cache.pop(cli_key, None)


def test_cli_help_failure_logs_real_cause_for_vad_and_no_gpu(monkeypatch, tmp_path):
    import io
    import subprocess

    cli_key = "/fake/whisper-cli-timeout-warn"
    Transcriber._cli_help_cache.pop(cli_key, None)
    vad_model = tmp_path / "vad.bin"
    vad_model.write_bytes(b"vad")
    wav = _write_silent_wav(tmp_path / "sample.wav", duration_sec=1.0)
    Path(str(wav) + ".txt").write_text("ok", encoding="utf-8")

    class HangingHelpProc:
        pid = None

        def __init__(self):
            self._killed = False
            self.stdout = io.StringIO("")
            self.stderr = io.StringIO("")

        def poll(self):
            return None if not self._killed else 1

        def wait(self, timeout=None):
            if not self._killed:
                raise subprocess.TimeoutExpired(["whisper-cli", "-h"], timeout or 0.05)
            return 1

        def terminate(self):
            self._killed = True

        def kill(self):
            self._killed = True

    class DoneProc:
        pid = None

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def fake_popen(cmd, **kwargs):
        if "-h" in cmd:
            return HangingHelpProc()
        return DoneProc()

    monkeypatch.setattr("core.transcriber.subprocess.Popen", fake_popen)
    monkeypatch.setattr(Transcriber, "_cli_help_timeout", 0.05)

    logs = []
    tr = Transcriber(
        cli_path=cli_key,
        use_gpu=False,
        vad_enabled=True,
        vad_model_path=str(vad_model),
        logger=logs.append,
    )
    assert tr.transcribe(str(wav), str(tmp_path), duration=1.0)
    assert any("tempo limite" in line.lower() and "vad" in line.lower() for line in logs)
    assert any("tempo limite" in line.lower() and "--no-gpu" in line.lower() for line in logs)
    assert cli_key not in Transcriber._cli_help_cache


@pytest.mark.parametrize(
    "stderr_steps,silent_mode",
    [
        ([22, 46, 69, 92, 100], False),
        ([55], False),
        ([], True),
    ],
)
def test_transcribe_single_observed_progress_and_silent_audio(
    monkeypatch, tmp_path, stderr_steps, silent_mode
):
    wav = _write_silent_wav(tmp_path / "clip.wav", duration_sec=4.0)
    events = []
    launched_cmd = []

    class FakeProc:
        pid = None

        def __init__(self, err_path):
            self._err_path = err_path
            self._step = 0
            # Emit one indeterminate poll before first percentage
            self._steps = [None] + list(stderr_steps)

        def poll(self):
            if self._step < len(self._steps):
                val = self._steps[self._step]
                self._step += 1
                if val is not None:
                    with open(self._err_path, "ab") as fh:
                        fh.write(
                            f"whisper_print_progress_callback: progress = {val:3d}%\n".encode("utf-8")
                        )
                return None
            return 0

        def wait(self, timeout=None):
            if self._step < len(self._steps):
                import subprocess
                raise subprocess.TimeoutExpired("whisper", timeout or 0.1)
            Path(str(wav) + ".txt").write_text("" if silent_mode else "texto", encoding="utf-8")
            return 0

    def fake_popen(cmd, **kwargs):
        launched_cmd.extend(cmd)
        return FakeProc(kwargs["stderr"].name)

    monkeypatch.setattr("core.transcriber.subprocess.Popen", fake_popen)
    tr = Transcriber(cli_path="/fake/pp-cli", progress_callback=events.append)
    monkeypatch.setattr(tr, "_get_cli_help", lambda: "  -pp, --print-progress\n")

    out = tr.transcribe(str(wav), str(tmp_path), duration=4.0)
    assert out is not None
    assert "--print-progress" in launched_cmd

    tr_events = [e for e in events if isinstance(e, dict) and e.get("stage") == "transcription"]
    assert tr_events[0]["indeterminate"] is True
    assert tr_events[-1]["percent"] == 100
    assert tr_events[-1]["indeterminate"] is False
    # All intermediate events must be < 100 and monotonic
    intermediate = tr_events[:-1]
    assert all(e["percent"] < 100 for e in intermediate)
    observed = [e["percent"] for e in intermediate if not e["indeterminate"]]
    assert observed == sorted(observed)
    if not silent_mode:
        assert observed  # received real non-5% progress values


def test_transcribe_single_does_not_emit_100_when_output_missing(monkeypatch, tmp_path):
    wav = _write_silent_wav(tmp_path / "missing.wav", duration_sec=2.0)
    events = []

    class FakeProc:
        pid = None

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr("core.transcriber.subprocess.Popen", lambda *a, **k: FakeProc())
    tr = Transcriber(progress_callback=events.append)
    monkeypatch.setattr(tr, "_get_cli_help", lambda: "")
    assert tr.transcribe(str(wav), str(tmp_path), duration=2.0) is None
    tr_events = [e for e in events if isinstance(e, dict) and e.get("stage") == "transcription"]
    assert not any(e.get("percent") == 100 for e in tr_events)


def test_six_unequal_chunks_weighted_monotonic_and_no_indeterminate_after_first(
    monkeypatch, tmp_path
):
    """6 unequal chunks weighted by owned duration; chunk 2+ never reverts to indeterminate."""
    wav = _write_silent_wav(tmp_path / "long6.wav", duration_sec=10.0)
    # Six unequal owned durations totaling 100s: [5, 10, 15, 20, 25, 25]
    owned_spans = [(0, 5), (5, 15), (15, 30), (30, 50), (50, 75), (75, 100)]
    fake_chunks = []
    for i, (os_s, oe_s) in enumerate(owned_spans):
        cpath = tmp_path / f"chunk_{i}.wav"
        cpath.write_bytes(b"fake")
        start = max(0.0, os_s - 2.0) if i > 0 else 0.0
        fake_chunks.append({
            "index": i,
            "path": str(cpath),
            "start": start,
            "length": (oe_s - start),
            "owned_start": float(os_s),
            "owned_end": float(oe_s),
        })

    monkeypatch.setattr(AudioProcessor, "split_wav_into_chunks", lambda *a, **k: fake_chunks)
    monkeypatch.setattr(AudioProcessor, "cleanup_chunk_artifacts", lambda *a, **k: None)

    events = []

    def fake_single(self, audio_path, output_dir=None, duration=None, set_segments=True):
        idx = int(Path(audio_path).stem.split("_")[-1])
        # Emit an initial indeterminate event (before first %) on every chunk
        self._progress({
            "stage": "transcription",
            "percent": 0,
            "indeterminate": True,
            "progress_observed": False,
        })
        if idx != 2:  # Chunk 2 simulates silent audio (no %)
            self._progress({
                "stage": "transcription",
                "percent": 50,
                "indeterminate": False,
                "progress_observed": True,
            })
        out = Path(str(audio_path) + ".txt")
        out.write_text("" if idx == 2 else f"c{idx}", encoding="utf-8")
        Path(str(audio_path) + ".srt").write_text(
            "" if idx == 2 else f"1\n00:00:00,100 --> 00:00:00,500\nc{idx}\n",
            encoding="utf-8",
        )
        return str(out)

    monkeypatch.setattr(Transcriber, "_transcribe_single", fake_single)

    tr = Transcriber(
        long_audio_threshold_seconds=5.0,
        chunk_seconds=2.0,
        progress_callback=events.append,
    )
    res = tr.transcribe(str(wav), str(tmp_path), duration=100.0)
    assert res is not None

    tr_events = [e for e in events if isinstance(e, dict) and e.get("stage") == "transcription"]
    # First event (chunk 1 before %) is indeterminate
    assert tr_events[0]["indeterminate"] is True
    # From chunk 2 onward, NEVER revert to indeterminate
    chunk2_plus = [e for e in tr_events if str(e.get("message", "")).startswith(("Pedaço 2/", "Pedaço 3/", "Pedaço 4/", "Pedaço 5/", "Pedaço 6/"))]
    assert chunk2_plus
    assert all(e["indeterminate"] is False for e in chunk2_plus)
    # Monotonic percentages and 100% ONLY at final event
    percents = [e["percent"] for e in tr_events]
    assert percents == sorted(percents)
    assert all(p < 100 for p in percents[:-1])
    assert percents[-1] == 100
    # Weighted check: after chunk 0 (5/100=5%), before chunk 1 finishes (15/100=15%)
    assert 5 in percents and 15 in percents and 30 in percents and 50 in percents and 75 in percents


@pytest.mark.parametrize("mode", ["failure", "cancel"])
def test_chunked_failure_or_cancel_never_emits_100(monkeypatch, tmp_path, mode):
    wav = _write_silent_wav(tmp_path / f"long_{mode}.wav", duration_sec=6.0)
    cancelled = {"flag": False}
    events = []

    def fake_single(self, audio_path, output_dir=None, duration=None, set_segments=True):
        if "part_001" in str(audio_path) or audio_path.endswith("_1.wav"):
            if mode == "cancel":
                cancelled["flag"] = True
            return None
        out = Path(str(audio_path) + ".txt")
        out.write_text("ok", encoding="utf-8")
        return str(out)

    monkeypatch.setattr(Transcriber, "_transcribe_single", fake_single)
    tr = Transcriber(
        long_audio_threshold_seconds=3.0,
        chunk_seconds=2.0,
        chunk_overlap_seconds=0.0,
        prefer_silence_chunks=False,
        progress_callback=events.append,
        cancel_check_callback=lambda: cancelled["flag"],
    )
    assert tr.transcribe(str(wav), str(tmp_path), duration=6.0) is None
    tr_events = [e for e in events if isinstance(e, dict) and e.get("stage") == "transcription"]
    assert not any(e.get("percent") == 100 for e in tr_events)


@pytest.mark.parametrize("with_duration", [True, False])
def test_audio_conversion_parses_ffmpeg_duration_or_uses_indeterminate(
    monkeypatch, tmp_path, with_duration
):
    import io

    src = tmp_path / "in.mp4"
    src.write_bytes(b"video")
    out_wav = tmp_path / "out.wav"
    events = []

    lines = []
    if with_duration:
        lines.append("  Duration: 00:01:40.00, start: 0.000000\n")
    lines.append("size= 256kB time=00:00:25.00 bitrate= 256.0kbits/s speed=4.0x\r")
    lines.append("size= 512kB time=00:00:75.00 bitrate= 256.0kbits/s speed=5.0x\r")
    stderr_bytes = "".join(lines).encode("utf-8")

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            self.stderr = io.BytesIO(stderr_bytes)
            self._done = False
            out_wav.write_bytes(b"RIFF" + b"\x00" * 64)

        def poll(self):
            return 0 if self._done else None

        def wait(self, timeout=None):
            self._done = True
            return 0

        def kill(self):
            self._done = True

    monkeypatch.setattr("core.audio.subprocess.Popen", FakePopen)
    proc = AudioProcessor(progress_callback=events.append)
    result = proc.convert_to_wav(str(src), str(tmp_path), "out")
    assert result == str(out_wav)

    conv = [e for e in events if isinstance(e, dict) and e.get("stage") == "conversion"]
    assert conv[0]["indeterminate"] is True
    assert conv[-1]["percent"] == 100 and conv[-1]["indeterminate"] is False
    if with_duration:
        determinate = [e["percent"] for e in conv[:-1] if not e["indeterminate"]]
        assert determinate == [25, 75]
    else:
        assert all(e["indeterminate"] is True for e in conv[:-1])


@pytest.mark.parametrize("duration_arg,ffmpeg_stderr,expect_indeterminate", [
    (None, "Duration: 00:01:00.00\ntime=00:00:30.00 size=512kB speed=2.0x\n", False),
    (None, "time=00:00:30.00 size=512kB speed=2.0x\n", True),
])
def test_streaming_handles_none_duration_and_parses_ffmpeg_duration(
    duration_arg, ffmpeg_stderr, expect_indeterminate
):
    import io
    from types import SimpleNamespace
    from core.streaming_downloader import StreamingDownloader

    events = []
    dl = StreamingDownloader(progress_callback=events.append)
    proc = SimpleNamespace(stderr=io.StringIO(ffmpeg_stderr))
    dl._monitor_ffmpeg_progress(proc, duration_arg)
    conv = [e for e in events if e.get("stage") == "conversion"]
    assert conv
    assert conv[-1]["indeterminate"] is expect_indeterminate
    if not expect_indeterminate:
        assert conv[-1]["percent"] == 50


def test_worker_streaming_fallback_ignores_late_events_and_two_track_video_vs_audio(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace
    from core.downloader import Downloader
    from core.worker import TranscriberWorker

    events = []
    worker = TranscriberWorker(lambda _: None, events.append, lambda: None)
    cfg = dict(
        output_dir=str(tmp_path),
        keep_video=False,
        keep_audio=False,
        use_streaming_pipeline=True,
        ffmpeg_path="ffmpeg",
        whisper_cli="whisper",
        whisper_model="small",
        whisper_language="pt",
        whisper_threads=0,
        whisper_beam_size=1,
        whisper_best_of=1,
        whisper_use_gpu=False,
        asr_audio_preprocess="off",
    )
    monkeypatch.setattr(worker, "_get_current_config", lambda: cfg)
    monkeypatch.setattr(worker, "_notify", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "_apply_asr_preprocess", lambda *a: SimpleNamespace(audio_hash="h"))
    monkeypatch.setattr("core.url_resolver.expand_input_urls", lambda items, **kw: items)
    for name in (
        "add_history",
        "update_video_media",
        "get_latest_transcription_for_source",
        "get_transcription_by_audio_hash",
        "save_transcription",
    ):
        monkeypatch.setattr("core.worker." + name, lambda *a, **kw: None)
    monkeypatch.setattr("core.worker.add_video", lambda *a, **kw: 1)
    monkeypatch.setattr("core.audio.AudioProcessor.get_wav_duration", lambda *a: 2.0)
    monkeypatch.setattr("core.audio.AudioProcessor.normalize_audio", lambda self, p, o: p)

    def fake_transcribe(self, audio, output, duration=None):
        Path(str(audio) + ".txt").write_text("ok", encoding="utf-8")
        return str(audio) + ".txt"

    monkeypatch.setattr(Transcriber, "transcribe", fake_transcribe)

    # 1. Streaming fails and holds onto callback to emit late stale event after fallback
    stale_cb_holder = {}

    def failing_stream(self, *args, **kwargs):
        stale_cb_holder["cb"] = self.progress_callback
        self.progress_callback({"stage": "download", "percent": 40, "speed": "1 MiB/s"})
        return None, None

    def audio_dl(self, *args, **kwargs):
        # Emit stale streaming event during traditional download -> must be ignored!
        stale_cb_holder["cb"]({"stage": "download", "percent": 88, "speed": "99 MiB/s"})
        self._progress_hook({"status": "downloading", "downloaded_bytes": 1024, "total_bytes": 2048, "_speed_str": "2 MiB/s"})
        self._progress_hook({"status": "finished", "downloaded_bytes": 2048, "total_bytes": 2048})
        wav = tmp_path / "audio.wav"
        wav.write_bytes(b"wav")
        return str(wav), {"id": "a1", "title": "A1"}

    monkeypatch.setattr("core.worker.StreamingDownloader.download_and_convert_streaming", failing_stream)
    monkeypatch.setattr(Downloader, "download_audio", audio_dl)

    res = worker.processar_lista(["https://example.com/a1"])
    assert res["success"] == 1
    dl_events = [e for e in events if isinstance(e, dict) and e.get("stage") == "download"]
    assert not any(e.get("speed") == "99 MiB/s" for e in dl_events)
    assert dl_events[-1]["percent"] == 100 and dl_events[-1]["indeterminate"] is False
    # Audio mode intermediate events are determinate and never 100 before return
    post_fallback_idx = max(
        i for i, e in enumerate(events)
        if isinstance(e, dict) and e.get("stage") == "pipeline_mode" and e.get("mode") == "traditional"
    )
    post_dl = [e for e in events[post_fallback_idx:] if isinstance(e, dict) and e.get("stage") == "download"]
    assert all(e["indeterminate"] is False for e in post_dl)
    assert all(e["percent"] < 100 for e in post_dl[:-1])

    # 2. Video mode (2 tracks) -> indeterminate with track_percent during download, 100% only on return
    events.clear()
    cfg.update(keep_video=True, use_streaming_pipeline=False)

    def video_dl(self, *args, **kwargs):
        self._progress_hook({"status": "downloading", "filename": "v", "downloaded_bytes": 50, "total_bytes": 100, "_percent_str": "50.0%", "_speed_str": "3 MiB/s"})
        self._progress_hook({"status": "finished", "filename": "v", "downloaded_bytes": 100, "total_bytes": 100})
        self._progress_hook({"status": "downloading", "filename": "a", "downloaded_bytes": 20, "total_bytes": 40, "_percent_str": "50.0%", "_speed_str": "3 MiB/s"})
        vid = tmp_path / "vid.mp4"
        vid.write_bytes(b"mp4")
        return str(vid), {"id": "v1", "title": "V1"}

    monkeypatch.setattr(Downloader, "download_video", video_dl)
    monkeypatch.setattr("core.audio.AudioProcessor.extract_audio", lambda self, v, o: str(tmp_path / "audio.wav"))

    res2 = worker.processar_lista(["https://example.com/v1"])
    assert res2["success"] == 1
    v_dl = [e for e in events if isinstance(e, dict) and e.get("stage") == "download"]
    assert all(e["indeterminate"] is True for e in v_dl[:-1])
    assert any(e.get("track_percent") == 50 for e in v_dl[:-1])
    assert v_dl[-1]["percent"] == 100 and v_dl[-1]["indeterminate"] is False

    # 3. Local file -> visible_stages hides download
    events.clear()
    local_mp4 = tmp_path / "local.mp4"
    local_mp4.write_bytes(b"mp4")
    monkeypatch.setattr("core.audio.AudioProcessor.convert_to_wav", lambda self, i, o, b, *a: str(tmp_path / "audio.wav"))
    res3 = worker.processar_lista([str(local_mp4)])
    assert res3["success"] == 1
    modes = [e for e in events if isinstance(e, dict) and e.get("stage") == "pipeline_mode"]
    assert modes and modes[0]["visible_stages"] == ["conversion", "transcription"]


def test_audio_conversion_streams_progress_in_real_time_without_4096_buffering(tmp_path):
    """C2: Small stderr writes (<4096 bytes) must arrive in real time (<1s), before process exit."""
    import sys
    import time

    out_wav = tmp_path / "rt.wav"
    script = (
        "import sys, time\n"
        f"open({str(out_wav)!r}, 'wb').write(b'RIFF' + b'\\x00'*64)\n"
        "sys.stderr.write('  Duration: 00:01:40.00, start: 0.000000\\n')\n"
        "sys.stderr.flush()\n"
        "for sec in (20, 50, 80):\n"
        "    time.sleep(0.20)\n"
        "    sys.stderr.write(f'size= 128kB time=00:00:{sec:02d}.00 speed=2.0x\\r')\n"
        "    sys.stderr.flush()\n"
        "time.sleep(0.35)\n"
    )

    arrivals = []
    t0 = time.monotonic()

    def on_progress(ev):
        if isinstance(ev, dict) and ev.get("stage") == "conversion":
            arrivals.append((time.monotonic() - t0, ev["percent"], ev.get("indeterminate")))

    proc = AudioProcessor(progress_callback=on_progress)
    ok, _ = proc._run_ffmpeg_conversion(
        [sys.executable, "-u", "-c", script],
        str(out_wav),
        cwd=str(tmp_path),
    )
    total_elapsed = time.monotonic() - t0
    assert ok is True
    # Progress 20%, 50%, 80% must arrive while the process is still running, each within 1s
    pct_times = {pct: ts for ts, pct, ind in arrivals if not ind and pct in (20, 50, 80)}
    assert set(pct_times.keys()) == {20, 50, 80}
    assert pct_times[20] < total_elapsed - 0.3
    assert pct_times[50] - pct_times[20] < 1.0
    assert pct_times[80] - pct_times[50] < 1.0
    assert arrivals[-1][1] == 100


def test_worker_conversion_no_regression_across_hq_normalize_and_preprocess(monkeypatch, tmp_path):
    """C3: Multi-step conversion (download_audio + normalize + preprocess) stays <=99%, monotonic, 100% once."""
    from types import SimpleNamespace
    from core.audio import AudioPreprocessResult
    from core.downloader import Downloader
    from core.worker import TranscriberWorker

    events = []
    worker = TranscriberWorker(lambda _: None, events.append, lambda: None)
    cfg = dict(
        output_dir=str(tmp_path),
        keep_video=False,
        keep_audio=True,
        audio_download_best_quality=True,
        use_streaming_pipeline=False,
        ffmpeg_path="ffmpeg",
        whisper_cli="whisper",
        whisper_model="small",
        whisper_language="pt",
        whisper_threads=0,
        whisper_beam_size=1,
        whisper_best_of=1,
        whisper_use_gpu=False,
        asr_audio_preprocess="light",
    )
    monkeypatch.setattr(worker, "_get_current_config", lambda: cfg)
    monkeypatch.setattr(worker, "_notify", lambda *a, **kw: None)
    monkeypatch.setattr("core.url_resolver.expand_input_urls", lambda items, **kw: items)
    for name in (
        "add_history",
        "update_video_media",
        "get_latest_transcription_for_source",
        "get_transcription_by_audio_hash",
        "save_transcription",
    ):
        monkeypatch.setattr("core.worker." + name, lambda *a, **kw: None)
    monkeypatch.setattr("core.worker.add_video", lambda *a, **kw: 1)
    monkeypatch.setattr("core.audio.AudioProcessor.get_wav_duration", lambda *a: 5.0)

    wav = tmp_path / "hq.wav"
    wav.write_bytes(b"wav")

    def fake_dl_audio(self, *args, **kwargs):
        # Downloader internal conversion emits 0 -> 60 -> 100
        self.progress_callback({"stage": "conversion", "percent": 0, "indeterminate": True, "message": "Extraindo..."})
        self.progress_callback({"stage": "conversion", "percent": 60, "indeterminate": False, "message": "Extraindo..."})
        self.progress_callback({"stage": "conversion", "percent": 100, "indeterminate": False, "message": "Concluído"})
        return str(wav), {"id": "hq1", "title": "HQ"}

    def fake_normalize(self, path, out_dir):
        # Normalize restarts at 0 -> 40 -> 100
        self.progress_callback({"stage": "conversion", "percent": 0, "indeterminate": True, "message": "Normalizando..."})
        self.progress_callback({"stage": "conversion", "percent": 40, "indeterminate": False, "message": "Normalizando..."})
        self.progress_callback({"stage": "conversion", "percent": 100, "indeterminate": False, "message": "Concluído"})
        return path

    def fake_preprocess(self, audio_path, preset="off", *, cancel_check=None):
        # Preprocess emits indeterminate then 100
        self.progress_callback({"stage": "conversion", "percent": 0, "indeterminate": True, "message": "Pré-processando..."})
        self.progress_callback({"stage": "conversion", "percent": 100, "indeterminate": False, "message": "Pré-processamento concluído"})
        return AudioPreprocessResult(
            path=audio_path,
            requested_preset="light",
            applied_preset="light",
            filter_graph="highpass=f=80",
            fallback_reason=None,
            source_audio_hash="h1",
            audio_hash="h2",
        )

    def fake_transcribe(self, audio, output, duration=None):
        Path(str(audio) + ".txt").write_text("ok", encoding="utf-8")
        return str(audio) + ".txt"

    monkeypatch.setattr(Downloader, "download_audio", fake_dl_audio)
    monkeypatch.setattr("core.audio.AudioProcessor.normalize_audio", fake_normalize)
    monkeypatch.setattr("core.audio.AudioProcessor.preprocess_for_asr", fake_preprocess)
    monkeypatch.setattr(Transcriber, "transcribe", fake_transcribe)

    res = worker.processar_lista(["https://example.com/hq1"])
    assert res["success"] == 1
    conv = [e for e in events if isinstance(e, dict) and e.get("stage") == "conversion"]
    percents = [e["percent"] for e in conv]
    assert percents == sorted(percents), f"Conversion regressed: {percents}"
    assert percents.count(100) == 1
    assert percents[-1] == 100
    assert all(p <= 99 for p in percents[:-1])
    # Operation text still updated across steps
    messages = [e.get("message") for e in conv]
    assert any("Normalizando" in str(m) for m in messages)
    assert any("Pré-processando" in str(m) for m in messages)


@pytest.mark.parametrize("fail_kind", ["normalize", "preprocess"])
def test_failed_normalize_or_preprocess_preserving_original_stops_indeterminate_before_transcription(
    monkeypatch, tmp_path, fail_kind
):
    """C5: When normalize or preprocess fails and keeps original, conversion animation stops before transcription."""
    from types import SimpleNamespace
    from core.downloader import Downloader
    from core.worker import TranscriberWorker

    events = []
    worker = TranscriberWorker(lambda _: None, events.append, lambda: None)
    cfg = dict(
        output_dir=str(tmp_path),
        keep_video=False,
        keep_audio=False,
        use_streaming_pipeline=False,
        ffmpeg_path="ffmpeg",
        whisper_cli="whisper",
        whisper_model="small",
        whisper_language="pt",
        whisper_threads=0,
        whisper_beam_size=1,
        whisper_best_of=1,
        whisper_use_gpu=False,
        asr_audio_preprocess="light" if fail_kind == "preprocess" else "off",
    )
    monkeypatch.setattr(worker, "_get_current_config", lambda: cfg)
    monkeypatch.setattr(worker, "_notify", lambda *a, **kw: None)
    monkeypatch.setattr("core.url_resolver.expand_input_urls", lambda items, **kw: items)
    for name in (
        "add_history",
        "update_video_media",
        "get_latest_transcription_for_source",
        "get_transcription_by_audio_hash",
        "save_transcription",
    ):
        monkeypatch.setattr("core.worker." + name, lambda *a, **kw: None)
    monkeypatch.setattr("core.worker.add_video", lambda *a, **kw: 1)
    monkeypatch.setattr("core.audio.AudioProcessor.get_wav_duration", lambda *a: 2.0)

    wav = _write_silent_wav(tmp_path / "orig.wav", duration_sec=2.0)
    monkeypatch.setattr(Downloader, "download_audio", lambda self, *a, **k: (str(wav), {"id": "o1", "title": "O1"}))

    if fail_kind == "normalize":
        monkeypatch.setattr(
            "core.audio.AudioProcessor._run_ffmpeg_conversion",
            lambda self, *a, **k: (False, "ffmpeg failed"),
        )
    else:
        monkeypatch.setattr("core.audio.AudioProcessor.normalize_audio", lambda self, p, o: p)

        class _FakeFailingPopen:
            def __init__(self, cmd, *args, **kwargs):
                self.pid = 999999
                self.returncode = 1
                # Write a valid WAV at the output path so only checking returncode != 0
                # can detect the FFmpeg failure.
                if cmd and str(cmd[-1]).endswith(".wav"):
                    Path(cmd[-1]).write_bytes(wav.read_bytes())
                stderr_fh = kwargs.get("stderr")
                if stderr_fh is not None and hasattr(stderr_fh, "write"):
                    stderr_fh.write(b"filter error\n")
                    stderr_fh.flush()

            def wait(self, timeout=None):
                return self.returncode

            def poll(self):
                return self.returncode

            def terminate(self):
                pass

            def kill(self):
                pass

        monkeypatch.setattr("core.audio.subprocess.Popen", _FakeFailingPopen)

    conv_snapshot_at_transcribe = []

    def fake_transcribe(self, audio, output, duration=None):
        conv_so_far = [e for e in events if isinstance(e, dict) and e.get("stage") == "conversion"]
        conv_snapshot_at_transcribe.extend(conv_so_far)
        Path(str(audio) + ".txt").write_text("ok", encoding="utf-8")
        return str(audio) + ".txt"

    monkeypatch.setattr(Transcriber, "transcribe", fake_transcribe)

    res = worker.processar_lista(["https://example.com/o1"])
    assert res["success"] == 1
    assert conv_snapshot_at_transcribe
    last_conv = conv_snapshot_at_transcribe[-1]
    assert last_conv["indeterminate"] is False
    assert "original" in str(last_conv.get("message", "")).lower()


def test_cli_help_slow_timeout_queried_once_per_transcription_and_not_cached_for_next(
    monkeypatch, tmp_path
):
    """C6: Slow/failing whisper-cli -h (>5s) is queried at most ONCE per transcription (across all chunks),
    and NOT cached for the next transcription."""
    import io
    import subprocess

    cli_key = "/fake/slow-help-whisper-cli"
    Transcriber._cli_help_cache.pop(cli_key, None)
    vad_model = tmp_path / "vad.bin"
    vad_model.write_bytes(b"vad")
    wav = _write_silent_wav(tmp_path / "multi_chunk.wav", duration_sec=6.0)

    help_calls = {"count": 0, "should_fail": True}

    class FakeHelpProc:
        pid = None

        def __init__(self, *, hang=False, out=""):
            self._hang = hang
            self._killed = False
            self.stdout = io.StringIO(out)
            self.stderr = io.StringIO("")

        def poll(self):
            return None if (self._hang and not self._killed) else (1 if self._hang else 0)

        def wait(self, timeout=None):
            if self._hang and not self._killed:
                raise subprocess.TimeoutExpired(["whisper-cli", "-h"], timeout or 0.05)
            return 1 if self._hang else 0

        def terminate(self):
            self._killed = True

        def kill(self):
            self._killed = True

    class DoneProc:
        pid = None

        def __init__(self, audio_arg):
            self._audio_arg = audio_arg

        def poll(self):
            return 0

        def wait(self, timeout=None):
            Path(str(self._audio_arg) + ".txt").write_text("ok", encoding="utf-8")
            Path(str(self._audio_arg) + ".srt").write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nok\n", encoding="utf-8"
            )
            return 0

    def fake_popen(cmd, **kwargs):
        if "-h" in cmd:
            help_calls["count"] += 1
            if help_calls["should_fail"]:
                return FakeHelpProc(hang=True)
            return FakeHelpProc(
                hang=False,
                out="  -pp, --print-progress\n  -ng, --no-gpu\n  --vad\n  --vad-model FNAME\n",
            )
        audio_arg = cmd[cmd.index("-f") + 1]
        return DoneProc(audio_arg)

    monkeypatch.setattr("core.transcriber.subprocess.Popen", fake_popen)
    monkeypatch.setattr(Transcriber, "_cli_help_timeout", 0.05)

    # First transcription: 3 chunks, slow timeout on -h -> MUST query -h ONLY ONCE total
    tr = Transcriber(
        cli_path=cli_key,
        use_gpu=False,
        vad_enabled=True,
        vad_model_path=str(vad_model),
        long_audio_threshold_seconds=3.0,
        chunk_seconds=2.0,
        chunk_overlap_seconds=0.0,
        prefer_silence_chunks=False,
    )
    assert tr.transcribe(str(wav), str(tmp_path), duration=6.0) is not None
    assert help_calls["count"] == 1
    assert cli_key not in Transcriber._cli_help_cache

    # Second transcription: -h now succeeds -> queried once more and cached
    help_calls["should_fail"] = False
    assert tr.transcribe(str(wav), str(tmp_path), duration=6.0) is not None
    assert help_calls["count"] == 2
    assert cli_key in Transcriber._cli_help_cache
    Transcriber._cli_help_cache.pop(cli_key, None)
