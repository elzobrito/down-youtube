"""Regression tests for GUI-PERF-015:
  - EV-827: StreamingDownloader rejecting empty WAV when M4A has moov at end,
    falling back to traditional mode, preserving pre-existing WAV, cleaning stale .tmp.wav.
  - EV-826: Separating conversion failure (erro_conversao) from download failure (erro_download)
    across audio HQ, audio compat, and video modes (including FFmpeg merge postprocessing),
    without picking up another video's WAV and supporting slash IDs via requested_downloads.

Organized into two sections:
  A. Defect reproduction tests (`test_defect_*`): fail on pre-015 code on behavioral assertions.
  B. Control tests (`test_control_*`): pass both before and after GUI-PERF-015.
"""

import gc
import http.server
import os
import shutil
import socketserver
import subprocess
import threading
import time
import wave
from pathlib import Path

import pytest
import yt_dlp

from config import Config
from core.audio import AudioProcessor
from core.downloader import Downloader
from core.streaming_downloader import StreamingDownloader
from core.transcriber import Transcriber
from core.worker import TranscriberWorker
from database import init_database, search_history, set_setting
from utils import runtime_stats


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    gc.collect()
    if hasattr(runtime_stats, "reset_child_shutdown"):
        runtime_stats.reset_child_shutdown()
    db = tmp_path / "pipeline-failures.db"
    cfg = Config()
    monkeypatch.setattr(cfg, "db_path", db)
    monkeypatch.setattr(cfg, "data_dir", tmp_path)
    Config._instance = cfg
    init_database()
    yield
    if hasattr(runtime_stats, "reset_child_shutdown"):
        runtime_stats.reset_child_shutdown()
    gc.collect()


def _find_mp4_atom_offsets(path: Path) -> dict:
    """Scan top-level MP4/M4A boxes and return {box_type: offset}."""
    data = path.read_bytes()
    offsets = {}
    pos = 0
    n = len(data)
    while pos + 8 <= n:
        size = int.from_bytes(data[pos : pos + 4], "big")
        box_type = data[pos + 4 : pos + 8].decode("ascii", errors="replace")
        offsets[box_type] = pos
        if size == 1 and pos + 16 <= n:
            size = int.from_bytes(data[pos + 8 : pos + 16], "big")
        elif size == 0:
            break
        if size < 8:
            break
        pos += size
    return offsets


def _make_noise_m4a(path: Path, *, faststart: bool = False, duration_sec: int = 16) -> Path:
    """Generate a real >=15s 128 kbps AAC M4A with noise (>200 KB)."""
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"anoisesrc=color=pink:sample_rate=44100:duration={duration_sec}",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
    ]
    if faststart:
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(str(path))
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return path


def _repack_faststart(src: Path, dst: Path) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(src), "-c", "copy", "-movflags", "+faststart", str(dst)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return dst


def _write_valid_asr_wav(path: Path, duration_sec: float = 0.5) -> Path:
    nframes = int(16000 * duration_sec)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x01\x00" * nframes)
    return path


def _start_http_server(
    directory: Path,
    *,
    chunk_size: int = 65536,
    delay_s: float = 0.0,
    not_found_paths=None,
):
    not_found = set(not_found_paths or ())

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(directory), **kwargs)

        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path in not_found:
                self.send_response(404)
                self.end_headers()
                return
            fpath = Path(self.translate_path(self.path))
            if not fpath.is_file():
                self.send_response(404)
                self.end_headers()
                return
            size = fpath.stat().st_size
            self.send_response(200)
            if fpath.suffix.lower() == ".m4a":
                self.send_header("Content-Type", "audio/mp4")
            elif fpath.suffix.lower() == ".mp4":
                self.send_header("Content-Type", "video/mp4")
            else:
                self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            try:
                with open(fpath, "rb") as fh:
                    while True:
                        chunk = fh.read(chunk_size)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        if delay_s > 0:
                            time.sleep(delay_s)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    class ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True
        daemon_threads = True

    srv = ReusableTCPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def _base_settings(out_dir: Path, *, keep_video=False, keep_audio=False, best_audio=False, streaming=False):
    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    set_setting("output_dir", str(out_dir))
    set_setting("ffmpeg_path", ffmpeg_bin)
    set_setting("keep_video", "1" if keep_video else "0")
    set_setting("keep_audio", "1" if keep_audio else "0")
    set_setting("audio_download_best_quality", "1" if best_audio else "0")
    set_setting("use_streaming_pipeline", "1" if streaming else "0")
    set_setting("notifications_enabled", "0")
    set_setting("asr_audio_preprocess", "off")
    return ffmpeg_bin


# ===========================================================================
# SECTION A — Defect reproduction tests (fail on pre-015 code)
# ===========================================================================


def test_defect_streaming_rejects_empty_wav_when_moov_at_end(tmp_path):
    """EV-827: M4A (>200 KB, >=15s 128 kbps noise) with moov after mdat produces a 0-frame WAV
    in pipe streaming; StreamingDownloader must reject it before publishing or emitting 100%."""
    media_dir = tmp_path / "srv"
    out_dir = tmp_path / "out"
    media_dir.mkdir()
    out_dir.mkdir()

    m4a = _make_noise_m4a(media_dir / "moov_end.m4a", faststart=False, duration_sec=16)
    assert m4a.stat().st_size > 200 * 1024, f"Test M4A too small: {m4a.stat().st_size} bytes"
    atoms = _find_mp4_atom_offsets(m4a)
    assert "moov" in atoms and "mdat" in atoms
    assert atoms["moov"] > atoms["mdat"], f"Expected moov after mdat, got {atoms}"

    srv, port = _start_http_server(media_dir)
    events = []
    logs = []
    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    try:
        sdl = StreamingDownloader(progress_callback=events.append, logger=logs.append)
        wav_path, info = sdl.download_and_convert_streaming(
            f"http://127.0.0.1:{port}/moov_end.m4a",
            str(out_dir),
            ffmpeg_bin,
        )
    finally:
        srv.shutdown()
        srv.server_close()

    assert wav_path is None and info is None, f"Streaming wrongly accepted empty WAV: {wav_path}"
    assert not (out_dir / "moov_end.wav").exists(), "Empty WAV must not be published"
    assert not (out_dir / "moov_end.tmp.wav").exists(), "Temp WAV must be cleaned up"
    conv_100 = [e for e in events if isinstance(e, dict) and e.get("stage") == "conversion" and e.get("percent") == 100]
    dl_100 = [e for e in events if isinstance(e, dict) and e.get("stage") == "download" and e.get("percent") == 100]
    assert conv_100 == [], f"Conversion must not report 100% on empty WAV: {conv_100}"
    assert dl_100 == [], f"Download must not report 100% on empty WAV: {dl_100}"


def test_defect_streaming_empty_wav_falls_back_to_traditional_with_samples(tmp_path, monkeypatch):
    """EV-827: When streaming rejects the empty WAV from a moov-at-end M4A, worker falls back
    to traditional download and hands a valid WAV with >0 frames to Transcriber."""
    media_dir = tmp_path / "srv"
    out_dir = tmp_path / "out"
    media_dir.mkdir()
    out_dir.mkdir()

    m4a = _make_noise_m4a(media_dir / "fallback_moov.m4a", faststart=False, duration_sec=16)
    assert m4a.stat().st_size > 200 * 1024
    atoms = _find_mp4_atom_offsets(m4a)
    assert atoms["moov"] > atoms["mdat"]

    _base_settings(out_dir, streaming=True)
    srv, port = _start_http_server(media_dir)
    url = f"http://127.0.0.1:{port}/fallback_moov.m4a"

    observed = {"frames": 0, "traditional_called": False}
    orig_download_audio = Downloader.download_audio

    def spy_download_audio(self, *args, **kwargs):
        observed["traditional_called"] = True
        return orig_download_audio(self, *args, **kwargs)

    def fake_transcribe(self, audio_path, output_dir, duration=None):
        with wave.open(str(audio_path), "rb") as wf:
            observed["frames"] = wf.getnframes()
        txt = Path(str(audio_path) + ".txt")
        txt.write_text("transcricao ok", encoding="utf-8")
        return str(txt)

    monkeypatch.setattr(Downloader, "download_audio", spy_download_audio)
    monkeypatch.setattr(Transcriber, "transcribe", fake_transcribe)

    events = []
    logs = []
    worker = TranscriberWorker(
        log_callback=logs.append,
        progress_callback=events.append,
        complete_callback=lambda: None,
    )
    try:
        res = worker.processar_url(url)
    finally:
        srv.shutdown()
        srv.server_close()

    assert res == "success"
    assert observed["traditional_called"] is True, "Worker did not fall back to traditional mode"
    assert observed["frames"] > 0, f"WAV delivered to Transcriber had {observed['frames']} frames"


def test_defect_streaming_failure_preserves_preexisting_wav_and_clears_stale_tmp(tmp_path):
    """Pre-existing {video_id}.wav must stay intact when streaming fails, and a stale
    valid {video_id}.tmp.wav from a previous run must be removed before streaming starts."""
    media_dir = tmp_path / "srv"
    out_dir = tmp_path / "out"
    media_dir.mkdir()
    out_dir.mkdir()

    m4a = _make_noise_m4a(media_dir / "keep_prev.m4a", faststart=False, duration_sec=16)
    assert m4a.stat().st_size > 200 * 1024

    pre_wav = out_dir / "keep_prev.wav"
    pre_wav.write_bytes(b"PREEXISTING_WAV_SENTINEL")
    stale_tmp = _write_valid_asr_wav(out_dir / "keep_prev.tmp.wav", duration_sec=0.5)
    assert stale_tmp.exists()

    srv, port = _start_http_server(media_dir)
    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    try:
        sdl = StreamingDownloader(progress_callback=lambda _: None, logger=lambda _: None)
        wav_path, info = sdl.download_and_convert_streaming(
            f"http://127.0.0.1:{port}/keep_prev.m4a",
            str(out_dir),
            ffmpeg_bin,
        )
    finally:
        srv.shutdown()
        srv.server_close()

    assert wav_path is None and info is None
    assert pre_wav.read_bytes() == b"PREEXISTING_WAV_SENTINEL", "Pre-existing WAV was overwritten!"
    assert not stale_tmp.exists(), "Stale .tmp.wav was not removed"


@pytest.mark.parametrize("mode", ["audio_hq", "audio_compat", "video"])
def test_defect_conversion_failure_separated_from_download(tmp_path, mode):
    """EV-826: When HTTP download succeeds (200 OK) with invalid media bytes rejected by real FFmpeg,
    history must record erro_conversao (with real FFmpeg diagnostic), download must show 100%,
    conversion must show failed, and visible_stages must be ['download', 'conversion']."""
    media_dir = tmp_path / "srv"
    out_dir = tmp_path / "out"
    media_dir.mkdir()
    out_dir.mkdir()

    ext = "mp4" if mode == "video" else "m4a"
    bad_file = media_dir / f"corrupt_{mode}.{ext}"
    bad_file.write_bytes(b"INVALID_MEDIA_PAYLOAD_FOR_FFMPEG_" * 531)  # ~17.5 KB

    _base_settings(
        out_dir,
        keep_video=(mode == "video"),
        keep_audio=(mode == "audio_hq"),
        best_audio=(mode == "audio_hq"),
        streaming=False,
    )
    srv, port = _start_http_server(media_dir)
    url = f"http://127.0.0.1:{port}/{bad_file.name}"

    events = []
    logs = []
    worker = TranscriberWorker(
        log_callback=logs.append,
        progress_callback=events.append,
        complete_callback=lambda: None,
    )
    try:
        res = worker.processar_url(url)
    finally:
        srv.shutdown()
        srv.server_close()

    assert res == "failed"
    hist = search_history(limit=10)
    assert hist, "Expected a history entry"
    status = hist[0][3]
    err_msg = hist[0][8] or ""
    assert status == "erro_conversao", f"[{mode}] Expected erro_conversao in history, got {status!r} ({err_msg!r})"
    assert err_msg.strip(), f"[{mode}] Expected non-empty conversion error message in history"
    if mode == "audio_hq":
        assert err_msg != "Falha ao converter audio HQ para WAV", (
            f"[{mode}] Expected real FFmpeg stderr in history.error_message, got generic message"
        )
        assert err_msg != "Falha no download/extracao"

    dl_events = [e for e in events if isinstance(e, dict) and e.get("stage") == "download"]
    conv_events = [e for e in events if isinstance(e, dict) and e.get("stage") == "conversion"]
    pm_events = [e for e in events if isinstance(e, dict) and e.get("stage") == "pipeline_mode"]

    assert dl_events, f"[{mode}] Expected download events"
    assert dl_events[-1].get("percent") == 100 and not dl_events[-1].get("failed"), (
        f"[{mode}] Download should finish at 100% without failed flag: {dl_events[-1]}"
    )
    assert conv_events and conv_events[-1].get("failed") is True, (
        f"[{mode}] Conversion should be marked failed: {conv_events[-1] if conv_events else None}"
    )
    assert pm_events and pm_events[-1].get("visible_stages") == ["download", "conversion"], (
        f"[{mode}] Expected visible_stages=['download', 'conversion'], got {pm_events[-1] if pm_events else None}"
    )


def test_defect_video_merge_postprocessing_failure_records_erro_conversao(tmp_path, monkeypatch):
    """When yt-dlp fails during FFmpeg merge in download_video (DownloadError wrapping
    PostProcessingError in exc_info[1]), worker must record erro_conversao and mark conversion failed."""
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    _base_settings(out_dir, keep_video=True, streaming=False)

    def fake_download_info(self, url, ydl_opts):
        self._progress_hook({
            "status": "finished",
            "downloaded_bytes": 12000,
            "total_bytes": 12000,
            "filename": str(out_dir / "mergefail.f137.mp4"),
            "info_dict": {"id": "mergefail", "title": "Merge Fail"},
        })
        pp_err = yt_dlp.utils.PostProcessingError("ffmpeg exited with code 1 while merging")
        raise yt_dlp.utils.DownloadError(
            "ERROR: Postprocessing: ffmpeg exited with code 1 while merging",
            exc_info=(yt_dlp.utils.PostProcessingError, pp_err, None),
        )

    monkeypatch.setattr(Downloader, "_download_info", fake_download_info)

    events = []
    worker = TranscriberWorker(
        log_callback=lambda _: None,
        progress_callback=events.append,
        complete_callback=lambda: None,
    )
    res = worker.processar_url("https://example.com/watch?v=mergefail")

    assert res == "failed"
    hist = search_history(limit=10)
    assert hist and hist[0][3] == "erro_conversao", f"Expected erro_conversao, got {hist}"
    dl_events = [e for e in events if isinstance(e, dict) and e.get("stage") == "download"]
    conv_events = [e for e in events if isinstance(e, dict) and e.get("stage") == "conversion"]
    pm_events = [e for e in events if isinstance(e, dict) and e.get("stage") == "pipeline_mode"]
    assert dl_events and dl_events[-1].get("percent") == 100 and not dl_events[-1].get("failed")
    assert conv_events and conv_events[-1].get("failed") is True
    assert pm_events and pm_events[-1].get("visible_stages") == ["download", "conversion"]


def test_defect_download_audio_ignores_other_video_wav_and_handles_slash_id(tmp_path, monkeypatch):
    """(a) download_audio(best_quality=False) must NOT pick up another video's *.wav when the
    expected WAV is missing, and must classify the failure as conversion.
    (b) When video_id contains '/', yt-dlp writes a⧸b.wav and reports it in requested_downloads[0]['filepath']."""
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    # Subcase A: another video's WAV exists, target WAV was not produced
    other_wav = _write_valid_asr_wav(out_dir / "other_video.wav", duration_sec=0.5)
    monkeypatch.setattr(Downloader, "_download_info", lambda self, url, opts: {"id": "missing_target"})

    dl = Downloader(logger=lambda _: None)
    wav_path, info = dl.download_audio("https://example.com/v1", str(out_dir), best_quality=False)
    assert wav_path is None and info is None, f"Picked up unrelated WAV: {wav_path}"
    assert getattr(dl, "last_failure_stage", None) == "conversion"
    assert other_wav.exists()

    # Subcase B: ID with slash -> yt-dlp stores sanitized filepath in requested_downloads[0]['filepath']
    slash_wav = _write_valid_asr_wav(out_dir / "a\u29f8b.wav", duration_sec=0.5)
    monkeypatch.setattr(
        Downloader,
        "_download_info",
        lambda self, url, opts: {
            "id": "a/b",
            "requested_downloads": [{"filepath": str(slash_wav)}],
        },
    )
    dl2 = Downloader(logger=lambda _: None)
    wav_path2, info2 = dl2.download_audio("https://example.com/a/b", str(out_dir), best_quality=False)
    assert wav_path2 == str(slash_wav), f"Failed to resolve slash-ID WAV from requested_downloads: {wav_path2}"
    assert info2 and info2["id"] == "a/b"


# ===========================================================================
# SECTION B — Control tests (pass both before and after GUI-PERF-015)
# ===========================================================================


def test_control_streaming_faststart_m4a_succeeds_without_fallback(tmp_path, monkeypatch):
    """Control: M4A (>200 KB) with moov before mdat (+faststart) succeeds in streaming
    without calling Downloader.download_audio."""
    media_dir = tmp_path / "srv"
    out_dir = tmp_path / "out"
    media_dir.mkdir()
    out_dir.mkdir()

    raw_m4a = _make_noise_m4a(media_dir / "raw.m4a", faststart=False, duration_sec=16)
    fast_m4a = _repack_faststart(raw_m4a, media_dir / "fast_ok.m4a")
    assert fast_m4a.stat().st_size > 200 * 1024
    atoms = _find_mp4_atom_offsets(fast_m4a)
    assert atoms["moov"] < atoms["mdat"], f"Expected moov before mdat, got {atoms}"

    _base_settings(out_dir, streaming=True)
    srv, port = _start_http_server(media_dir)
    url = f"http://127.0.0.1:{port}/fast_ok.m4a"

    observed = {"frames": 0, "traditional_called": False}

    def fail_if_traditional(self, *args, **kwargs):
        observed["traditional_called"] = True
        raise AssertionError("Traditional fallback should not run for faststart M4A")

    def fake_transcribe(self, audio_path, output_dir, duration=None):
        with wave.open(str(audio_path), "rb") as wf:
            observed["frames"] = wf.getnframes()
        txt = Path(str(audio_path) + ".txt")
        txt.write_text("ok", encoding="utf-8")
        return str(txt)

    monkeypatch.setattr(Downloader, "download_audio", fail_if_traditional)
    monkeypatch.setattr(Transcriber, "transcribe", fake_transcribe)

    worker = TranscriberWorker(
        log_callback=lambda _: None,
        progress_callback=lambda _: None,
        complete_callback=lambda: None,
    )
    try:
        res = worker.processar_url(url)
    finally:
        srv.shutdown()
        srv.server_close()

    assert res == "success"
    assert observed["traditional_called"] is False
    assert observed["frames"] > 0


@pytest.mark.parametrize("mode", ["audio_hq", "audio_compat", "video"])
def test_control_real_download_http_404_records_erro_download(tmp_path, mode):
    """Control: Real HTTP 404 download failure must continue recording erro_download
    with download marked failed and visible_stages == ['download']."""
    media_dir = tmp_path / "srv"
    out_dir = tmp_path / "out"
    media_dir.mkdir()
    out_dir.mkdir()

    _base_settings(
        out_dir,
        keep_video=(mode == "video"),
        keep_audio=(mode == "audio_hq"),
        best_audio=(mode == "audio_hq"),
        streaming=False,
    )
    srv, port = _start_http_server(media_dir, not_found_paths={"/missing.m4a"})
    url = f"http://127.0.0.1:{port}/missing.m4a"

    events = []
    worker = TranscriberWorker(
        log_callback=lambda _: None,
        progress_callback=events.append,
        complete_callback=lambda: None,
    )
    try:
        res = worker.processar_url(url)
    finally:
        srv.shutdown()
        srv.server_close()

    assert res == "failed"
    hist = search_history(limit=10)
    assert hist and hist[0][3] == "erro_download", f"[{mode}] Expected erro_download, got {hist}"
    dl_events = [e for e in events if isinstance(e, dict) and e.get("stage") == "download"]
    pm_events = [e for e in events if isinstance(e, dict) and e.get("stage") == "pipeline_mode"]
    assert dl_events and dl_events[-1].get("failed") is True
    assert pm_events and pm_events[-1].get("visible_stages") == ["download"]


def test_control_cancel_during_streaming_and_conversion_never_falls_back_or_records_error(
    tmp_path, monkeypatch
):
    """Control (GUI-PERF-014): Cancelling during streaming or during FFmpeg conversion must
    return 'cancelled', never fall back to traditional mode, and never record erro_conversao
    or erro_download in history."""
    media_dir = tmp_path / "srv"
    out_dir = tmp_path / "out"
    media_dir.mkdir()
    out_dir.mkdir()

    _make_noise_m4a(media_dir / "slow_stream.m4a", faststart=True, duration_sec=16)

    # Subcase A: cancel during throttled streaming
    _base_settings(out_dir, streaming=True)
    srv, port = _start_http_server(media_dir, chunk_size=8192, delay_s=0.05)
    url = f"http://127.0.0.1:{port}/slow_stream.m4a"
    fallback_called = []
    orig_download_audio = Downloader.download_audio
    monkeypatch.setattr(
        Downloader,
        "download_audio",
        lambda *a, **k: fallback_called.append("download_audio") or (None, None),
    )

    worker_ref = {}

    def progress_cb(ev):
        if isinstance(ev, dict) and ev.get("stage") == "download" and (ev.get("percent") or 0) >= 1:
            worker_ref["w"].cancelar()

    worker = TranscriberWorker(
        log_callback=lambda _: None,
        progress_callback=progress_cb,
        complete_callback=lambda: None,
    )
    worker_ref["w"] = worker
    try:
        res = worker.processar_url(url)
    finally:
        srv.shutdown()
        srv.server_close()

    assert res == "cancelled"
    assert fallback_called == [], f"Fallback wrongly triggered after cancel: {fallback_called}"
    assert search_history(limit=10) == [], f"Unexpected history entry on cancel: {search_history(limit=10)}"

    # Subcase B: cancel during FFmpeg conversion after download succeeded (audio HQ)
    out_dir2 = tmp_path / "out2"
    out_dir2.mkdir()
    _base_settings(out_dir2, keep_audio=True, best_audio=True, streaming=False)
    monkeypatch.setattr(Downloader, "download_audio", orig_download_audio)

    src_m4a = media_dir / "slow_stream.m4a"
    dst_m4a = out_dir2 / "hqcancel.m4a"
    shutil.copy2(src_m4a, dst_m4a)
    monkeypatch.setattr(
        Downloader,
        "_download_info",
        lambda self, u, opts: {"id": "hqcancel", "title": "HQ Cancel"},
    )

    worker2_ref = {}
    orig_convert = AudioProcessor.convert_to_wav

    def cancel_during_convert(self, *args, **kwargs):
        worker2_ref["w"].cancelar()
        return orig_convert(self, *args, **kwargs)

    monkeypatch.setattr(AudioProcessor, "convert_to_wav", cancel_during_convert)
    worker2 = TranscriberWorker(
        log_callback=lambda _: None,
        progress_callback=lambda _: None,
        complete_callback=lambda: None,
    )
    worker2_ref["w"] = worker2
    res2 = worker2.processar_url("https://example.com/hqcancel")
    assert res2 == "cancelled"
    assert search_history(limit=10) == [], f"Unexpected history entry on conversion cancel: {search_history(limit=10)}"
