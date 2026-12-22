"""Runtime stats helpers for the general stats panel."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.downloader import Downloader
from core.transcriber import Transcriber
from core.worker import TranscriberWorker
from utils import runtime_stats as metrics
from utils.runtime_stats import GeneratedFiles, dir_delta_mb, path_size_mb

MIB = 1024 ** 2


def test_path_and_delta_mb(tmp_path):
    f = tmp_path / "blob.bin"
    f.write_bytes(b"x" * (2 * 1024 * 1024))  # 2 MiB
    size = path_size_mb(str(f))
    assert 1.9 <= size <= 2.1
    base = path_size_mb(str(tmp_path))
    f2 = tmp_path / "more.bin"
    f2.write_bytes(b"y" * (1024 * 1024))
    delta = dir_delta_mb(str(tmp_path), base - 0.01)
    assert delta >= 0.9


def test_generated_files_never_walks_directories_with_10000_files(tmp_path, monkeypatch):
    from utils.runtime_stats import file_size_mb, known_files_size_mb

    big_dir = tmp_path / "out_10k"
    big_dir.mkdir()
    # Create 10,000 synthetic files in output_dir
    for i in range(10000):
        fd = os.open(str(big_dir / f"f_{i:05d}.tmp"), os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)

    known_media = big_dir / "vid123.wav"
    known_media.write_bytes(b"a" * (2 * 1024 * 1024))  # 2 MiB
    local_file = tmp_path / "local_input.mp4"
    local_file.write_bytes(b"b" * (3 * 1024 * 1024))  # 3 MiB

    def forbid_walk(*_args, **_kwargs):
        raise AssertionError("os.walk must not be called")

    monkeypatch.setattr(os, "walk", forbid_walk)

    assert 1.9 <= file_size_mb(str(known_media)) <= 2.1
    assert file_size_mb(str(big_dir)) == 0.0
    assert 4.9 <= known_files_size_mb([str(known_media), str(local_file), str(known_media)]) <= 5.1

    outputs = GeneratedFiles()
    txt = big_dir / "vid123.wav.txt"
    deleted = big_dir / "deleted.wav"
    outputs.watch(known_media, txt, deleted)
    deleted.write_bytes(b"discard")
    txt.write_bytes(b"hello")
    link = tmp_path / "second.txt"
    outputs.watch(link)
    link.hardlink_to(txt)
    outputs.retain(known_media, txt, txt, link, deleted)
    deleted.unlink()
    assert outputs.total() == txt.stat().st_size


def test_system_and_app_cpu_are_independent_and_normalized(monkeypatch):
    ticks = iter([(100, 500), (150, 700), None])
    clock = iter([0, 1, 2])
    cpu = iter([1, 3, 3])
    monkeypatch.setattr(metrics, "_system_ticks", lambda: next(ticks))
    monkeypatch.setattr(metrics, "time", SimpleNamespace(
        process_time=lambda: next(cpu), monotonic=lambda: next(clock)))
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    monitor = metrics.CpuMonitor()
    monitor.sample()
    assert monitor.latest == (None, None)
    monitor.sample()
    assert monitor.latest == (75, 25)
    monitor.sample()
    assert monitor.latest == (None, 0)


def test_whisper_rate_limit_cpu_threads_and_pid_reuse(monkeypatch):
    now = [10.0]
    reads = []

    def read(path):
        assert str(path) == "/proc/4242/stat"
        reads.append(now[0])
        fields = ["S"] + ["0"] * 19
        fields[11], fields[12] = str(100 * len(reads)), "50"
        fields[17], fields[19] = "7", "99" if len(reads) < 3 else "100"
        return ("4242 (name with ) spaces) " + " ".join(fields)).encode()

    monkeypatch.setattr(metrics, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(os, "sysconf", lambda key: 100, raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    sampler = metrics.WhisperSampler(SimpleNamespace(pid=4242))
    assert sampler.sample() == (None, 7)
    now[0] += 0.5
    assert sampler.sample() == (None, 7)
    now[0] += 0.5
    assert sampler.sample() == (25, 7)
    now[0] += 1
    assert sampler.sample() == (None, None)
    assert sampler.sample() == (None, None)
    assert reads == [10, 11, 12]


@pytest.mark.parametrize("requested,effective", [(0, 8), (3, 3)])
def test_transcriber_without_pid_reports_only_settings(monkeypatch, tmp_path, requested, effective):
    events, command = [], []
    audio = tmp_path / "input.wav"
    audio.touch()
    audio.with_suffix(".wav.txt").write_text("ok")
    polls = iter([None, 0])

    def spawn(cmd, **kwargs):
        command.extend(cmd)
        return SimpleNamespace(poll=lambda: next(polls, 0), wait=lambda timeout=None: 0)

    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    monkeypatch.setattr("core.transcriber.subprocess.Popen", spawn)
    monkeypatch.setattr("core.transcriber.time.sleep", lambda _: None)
    tr = Transcriber(threads=requested, progress_callback=events.append)
    monkeypatch.setattr(tr, "_get_cli_help", lambda: "")
    assert tr.transcribe(str(audio), str(tmp_path), duration=10)
    assert command[command.index("-t") + 1] == str(effective)
    progress = [e for e in events if isinstance(e, dict)]
    assert len(progress) == 2
    for event in progress:
        assert event["threads"] == requested and event["effective_threads"] == effective
        assert event["observed_threads"] is event["whisper_cpu_percent"] is None
        assert not any("pid" in key for key in event)


@pytest.mark.parametrize("first,second", [(3, 60), (60, 3), (60, 60)])
def test_download_two_tracks_resume_cache_and_estimates(first, second):
    updates = []
    dl = Downloader(updates.append)

    def send(key, amount, total, status="downloading"):
        dl._progress_hook(dict(status=status, filename=key, downloaded_bytes=amount * MIB,
                               total_bytes=total * MIB, _speed_str="1 MiB/s"))
        return updates[-1]["item_downloaded_bytes"] / MIB

    dl._progress_hook(dict(filename="cached", status="finished", total_bytes=33 * MIB))
    assert updates[-1]["item_downloaded_bytes"] == 0
    assert send("audio", 0, 100) == 0
    assert send("audio", first, 900) == first
    assert send("audio", first, first, "finished") == first
    assert send("video", second, second, "finished") == first + second
    assert send("video", second, second, "finished") == first + second
    assert updates[-1]["speed"] == "-" and not updates[-1]["download_active"]
    dl = Downloader(updates.append)
    assert send("resumed", 40, 100) == 40
    assert send("resumed", 15, 100) == 40
    assert send("resumed", 100, 100, "finished") == 100
    dl = Downloader(updates.append)
    assert send("partial", 8, 500) == 8
    assert send("partial", 40, 40, "finished") == 40


@pytest.fixture
def worker_case(tmp_path, monkeypatch):
    events = []
    worker = TranscriberWorker(lambda _: None, events.append, lambda: None)
    cfg = dict(output_dir=str(tmp_path), keep_video=True, keep_audio=False,
               ffmpeg_path="ffmpeg", whisper_cli="whisper", whisper_model="small",
               whisper_language="pt", whisper_threads=0, whisper_beam_size=1,
               whisper_best_of=1, whisper_use_gpu=False)
    monkeypatch.setattr(worker, "_get_current_config", lambda: cfg)
    monkeypatch.setattr(worker, "_notify", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "_apply_asr_preprocess", lambda *a: SimpleNamespace(audio_hash="x"))
    monkeypatch.setattr("core.url_resolver.expand_input_urls", lambda items, **kw: items)
    for name in ("add_history", "update_video_media", "get_latest_transcription_for_source",
                 "get_transcription_by_audio_hash", "save_transcription"):
        monkeypatch.setattr("core.worker." + name, lambda *a, **kw: None)
    monkeypatch.setattr("core.worker.add_video", lambda *a, **kw: 1)

    def convert(self, source, directory, name, *args):
        path = Path(directory) / (name + ".wav")
        path.write_bytes(b"temporary")
        self.progress_callback({"stage": "conversion", "size_mb": 600})
        return str(path)

    def transcribe(self, audio, output, duration):
        Path(audio + ".txt").write_bytes(b"hello")
        Path(audio + ".srt").write_bytes(b"sub")
        return audio + ".txt"

    monkeypatch.setattr("core.audio.AudioProcessor.convert_to_wav", convert)
    monkeypatch.setattr("core.audio.AudioProcessor.extract_audio",
                        lambda self, source, directory: convert(self, source, directory, Path(source).stem))
    monkeypatch.setattr("core.audio.AudioProcessor.get_wav_duration", lambda *a: 1)
    monkeypatch.setattr(Transcriber, "transcribe", transcribe)
    return worker, cfg, events


def test_worker_batch_includes_only_retained_files(worker_case, tmp_path, monkeypatch):
    worker, cfg, events = worker_case
    local = tmp_path / "input.mp4"
    local.write_bytes(b"local data")
    cached = tmp_path / "cached.mp4"
    cached.write_bytes(b"old file")

    def fake_subproc(op, url, opts, **kwargs):
        key = url.split("/")[-1]
        info = {"id": key, "ext": "mp4"}
        on_match = kwargs.get("on_match")
        if on_match:
            on_match({"id": key, "ext": "mp4", "incomplete": False})
        hook = kwargs.get("on_progress") or kwargs.get("progress_callback")
        if key == "cached":
            hook(dict(status="finished", total_bytes=cached.stat().st_size))
        else:
            for track, size in (("v", 60), ("a", 3)):
                hook(dict(status="downloading", filename=track,
                          downloaded_bytes=size * MIB, _speed_str="4 MiB/s"))
                hook(dict(status="finished", filename=track, downloaded_bytes=size * MIB))
            (tmp_path / f"{key}.mp4").write_bytes(b"merged")
        return info

    monkeypatch.setattr("core.downloader.run_ytdlp_subprocess", fake_subproc)
    result = worker.processar_lista([str(local), "https://example.com/one",
                                     "https://example.com/cached", "https://example.com/two"])
    assert result["success"] == 4
    stats = [e for e in events if isinstance(e, dict) and e["stage"] == "stats"]
    ends = [e for e in stats if e["item_finished"]]
    assert [e["downloaded_bytes"] / MIB for e in ends] == [0, 63, 63, 126]
    assert ends[0]["generated_bytes"] == 8
    kept = [p for p in tmp_path.iterdir() if p not in (local, cached)]
    assert not any(p.suffix == ".wav" for p in kept)
    assert ends[-1]["generated_bytes"] == sum(p.stat().st_size for p in kept) == 44
    assert any(e["download_active"] for e in stats)
    assert not any(e["download_active"] for e in ends)


@pytest.mark.parametrize("fallback", [True, False])
def test_streaming_bytes_unavailable_or_traditional_fallback(worker_case, tmp_path, monkeypatch, fallback):
    worker, cfg, events = worker_case
    cfg.update(use_streaming_pipeline=True, keep_video=False, keep_audio=True)
    wav = tmp_path / "stream.wav"

    def stream(self, *args, **kw):
        if fallback:
            return None, None
        wav.write_bytes(b"wav")
        return str(wav), {"id": "stream"}

    def traditional(self, *args, **kw):
        self.outputs.watch(wav)
        self._progress_hook(dict(status="finished", downloaded_bytes=8 * MIB))
        wav.write_bytes(b"wav")
        return str(wav), {"id": "stream"}

    monkeypatch.setattr("core.worker.StreamingDownloader.download_and_convert_streaming", stream)
    monkeypatch.setattr(Downloader, "download_audio", traditional)
    monkeypatch.setattr("core.audio.AudioProcessor.normalize_audio", lambda self, path, out: path)
    assert worker.processar_lista(["https://example.com/stream"])["success"] == 1
    stats = [e for e in events if isinstance(e, dict) and e["stage"] == "stats"]
    assert any(e["downloaded_bytes"] is None for e in stats)
    assert stats[-1]["downloaded_bytes"] == (8 * MIB if fallback else None)
    assert stats[-1]["generated_bytes"] == 11
    assert not stats[-1]["download_active"]


def test_proc_unavailable_does_not_substitute_python_threads(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(Path, "read_bytes", missing)
    monkeypatch.setattr(metrics, "open", missing, raising=False)
    assert metrics._system_ticks() is None
    assert metrics.WhisperSampler(SimpleNamespace(pid=123)).sample() == (None, None)


def test_partial_download_on_worker_failure_keeps_byte_count_and_stops_speed(worker_case, monkeypatch):
    worker, _, events = worker_case

    def fail(url):
        Downloader(worker._update_progress)._progress_hook({
            "status": "downloading", "downloaded_bytes": 8 * MIB,
            "total_bytes": 500 * MIB, "_speed_str": "10 MiB/s",
        })
        raise RuntimeError("transfer interrupted")

    monkeypatch.setattr(worker, "processar_url", fail)
    with pytest.raises(RuntimeError, match="transfer interrupted"):
        worker.processar_lista(["https://example.com/partial"])
    assert events[-1]["downloaded_bytes"] == 8 * MIB
    assert not events[-1]["download_active"]


PMON = {name: idx for idx, name in enumerate("gpu pid type sm mem enc dec jpg ofa fb ccpm command".split())}


def test_pmon_only_uses_current_child_and_three_second_window(monkeypatch):
    now = [10.0]
    monkeypatch.setattr(metrics, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr("utils.runtime_stats.shutil.which", lambda name: None)
    monitor = metrics.GpuMonitor()
    child = SimpleNamespace(pid=200)
    monitor.attach(child)
    monitor._consume(PMON, "0 201 C 94 1 0 0 - - 900 - other")
    assert monitor.sample(child) == {}
    monitor._consume(PMON, "1 200 C 0 30 0 0 - - 774 - whisper-cli")
    measured = monitor.sample(child)
    assert measured == dict(gpu_index=1, gpu_percent=0, gpu_memory_mib=774, gpu_sample_at=10)
    now[0] += 2.9
    assert monitor.sample(child) == measured
    now[0] += .2
    assert monitor.sample(child) == {}
    monitor._consume(PMON, "1 200 C - 30 0 0 - - 779 - whisper-cli")
    assert monitor.sample(child)["gpu_percent"] is None
    assert monitor.sample(child)["gpu_memory_mib"] == 779
    other = SimpleNamespace(pid=200)
    monitor.attach(other)
    assert not monitor.sample(other) and not monitor.sample(child)
    monitor._consume(PMON, "1 200 C 78 33 0 0 - - N/A - whisper-cli")
    assert monitor.sample(other)["gpu_percent"] == 78
    assert monitor.sample(other)["gpu_memory_mib"] is None
    monitor.close()


def test_monitor_unavailable_or_missing_pid_does_not_block(monkeypatch):
    starts = []

    def missing(command, **kwargs):
        starts.append(command)
        raise FileNotFoundError

    monkeypatch.setattr(metrics.sys, "platform", "linux")
    monkeypatch.setattr(metrics.shutil, "which", lambda name: name)
    monkeypatch.setattr(metrics.subprocess, "Popen", missing)
    monitor = metrics.GpuMonitor()
    monitor.attach(SimpleNamespace())
    assert not starts
    for pid in range(100, 106):
        child = SimpleNamespace(pid=pid)
        monitor.attach(child)
        assert not monitor.sample(child)
    monitor.close()
    assert len(starts) == 1
    assert starts[0][-6:] == ["nvidia-smi", "pmon", "-s", "um", "-d", "1"]


def test_unexpected_pmon_exit_clears_readings(monkeypatch):
    import io
    monitor = metrics.GpuMonitor()
    child = SimpleNamespace(pid=200)
    monkeypatch.setattr(metrics.shutil, "which", lambda name: None)
    monitor.attach(child)
    stream = io.StringIO("# gpu pid type sm mem fb command\n# Idx # C/G % % MB name\n0 200 C 80 32 775 whisper\n")
    monitor._process = SimpleNamespace(stdout=stream)
    monitor._read()
    assert not monitor.sample(child)


def test_tk_gpu_ttl_is_independent_of_cpu_and_terminal_backend_remains(monkeypatch):
    from gui.app import YouTubeTranscriberApp
    import gui.app as gui

    now = [12.8]
    monkeypatch.setattr(gui, "time", SimpleNamespace(monotonic=lambda: now[0]))
    samples = []
    panel = SimpleNamespace(update_cpu=lambda *args: None, update_threads=lambda *args: None,
                            update_gpu=lambda *args: samples.append(args))
    app = YouTubeTranscriberApp.__new__(YouTubeTranscriberApp)
    app._terminal = False
    app._cpu_monitor = None
    app.download_tab = SimpleNamespace(stats_panel=panel)
    tr = dict(item_index=1, backend="CUDA0", gpu_sample_at=10, gpu_percent=60,
              gpu_memory_mib=774, sample_at=10)
    job = SimpleNamespace(progress={"by_stage": {"stats": {"item_index": 1}, "transcription": tr}})
    app._refresh_general_stats(job)
    assert samples[-1] == ("CUDA0", 60, 774)
    now[0] += 0.3
    app._refresh_general_stats(job)
    assert samples[-1] == ("CUDA0", None, None)
    tr["gpu_sample_at"] = now[0]
    app._terminal = True
    app._refresh_general_stats(job)
    assert samples[-1] == ("CUDA0", None, None)
    tr["item_index"] = 2
    app._refresh_general_stats(job)
    assert samples[-1] == (None, None, None)
