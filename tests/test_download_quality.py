"""Unit tests for video download quality presets (yt-dlp format selection)."""

from core.downloader import (
    Downloader,
    VIDEO_FORMAT_BEST,
    VIDEO_FORMAT_COMPAT,
)


def test_video_format_spec_compat_vs_best():
    assert Downloader.video_format_spec(False) == VIDEO_FORMAT_COMPAT
    assert Downloader.video_format_spec(True) == VIDEO_FORMAT_BEST
    assert Downloader.video_format_spec(False) == "bestvideo+bestaudio/best"
    assert Downloader.video_format_spec(True) == "bv*+ba/b"


def test_video_merge_format_mp4_vs_mkv():
    assert Downloader.video_merge_format(False) == "mp4"
    assert Downloader.video_merge_format(True) == "mkv"


def test_download_video_passes_best_quality_opts(monkeypatch, tmp_path):
    captured = {}

    def fake_subproc(op, url, opts, **kwargs):
        captured["opts"] = opts
        out = tmp_path / "vid123.mkv"
        out.write_bytes(b"fake")
        return {"id": "vid123", "display_id": "vid123"}

    monkeypatch.setattr("core.downloader.run_ytdlp_subprocess", fake_subproc)

    path, info = Downloader().download_video(
        "https://www.youtube.com/watch?v=vid123",
        str(tmp_path),
        best_quality=True,
    )
    assert path and path.endswith("vid123.mkv")
    assert info["id"] == "vid123"
    assert captured["opts"]["format"] == VIDEO_FORMAT_BEST
    assert captured["opts"]["merge_output_format"] == "mkv"
    assert "extractor_args" not in captured["opts"]


def test_download_video_compat_defaults(monkeypatch, tmp_path):
    captured = {}

    def fake_subproc(op, url, opts, **kwargs):
        captured["opts"] = opts
        out = tmp_path / "abc.mp4"
        out.write_bytes(b"fake")
        return {"id": "abc"}

    monkeypatch.setattr("core.downloader.run_ytdlp_subprocess", fake_subproc)

    path, _info = Downloader().download_video(
        "https://www.youtube.com/watch?v=abc",
        str(tmp_path),
        best_quality=False,
    )
    assert path.endswith("abc.mp4")
    assert captured["opts"]["format"] == VIDEO_FORMAT_COMPAT
    assert captured["opts"]["merge_output_format"] == "mp4"
    assert "extractor_args" not in captured["opts"]


def test_download_audio_format_unchanged_by_best_quality_flag(monkeypatch, tmp_path):
    """Audio transcription path must stay bestaudio/best regardless of video flag."""
    captured = {}

    def fake_subproc(op, url, opts, **kwargs):
        captured["opts"] = opts
        wav = tmp_path / "aud.wav"
        wav.write_bytes(b"RIFF")
        return {"id": "aud"}

    monkeypatch.setattr("core.downloader.run_ytdlp_subprocess", fake_subproc)

    path, _ = Downloader().download_audio(
        "https://www.youtube.com/watch?v=aud",
        str(tmp_path),
    )
    assert path
    assert captured["opts"]["format"] == "bestaudio/best"


def test_height_limit_is_strict_for_both_presets():
    assert Downloader.video_format_spec(True, 1080) == "bv*[height<=1080]+ba/b[height<=1080]"
    assert Downloader.video_format_spec(False, 480) == "bestvideo[height<=480]+bestaudio/best[height<=480]"


def _limited(monkeypatch, tmp_path, answer):
    from core.download_process import DownloadSubprocessError

    calls, questions = [], []

    def fake_subproc(op, url, opts, **kwargs):
        calls.append(dict(opts))
        if "height<=" in opts["format"]:
            raise DownloadSubprocessError("ERROR: Requested format is not available. Use --list-formats")
        (tmp_path / "v.mp4").write_bytes(b"fake")
        return {"id": "v"}

    monkeypatch.setattr("core.downloader.run_ytdlp_subprocess", fake_subproc)
    downloader = Downloader()
    downloader.max_height = 720
    if answer is not None:
        downloader.confirm_above_limit = lambda limit: questions.append(limit) or answer
    path, _ = downloader.download_video("https://exemplo.org/v", str(tmp_path))
    return downloader, path, calls, questions


def test_above_limit_needs_consent(monkeypatch, tmp_path):
    for answer in (False, None):
        downloader, path, calls, _ = _limited(monkeypatch, tmp_path, answer)
        assert path is None and len(calls) == 1
        assert "720p" in downloader.last_error and downloader.last_failure_stage == "download"


def test_accepted_limit_downloads_the_smallest_available(monkeypatch, tmp_path):
    _, path, calls, questions = _limited(monkeypatch, tmp_path, True)
    assert path.endswith("v.mp4") and questions == [720]
    assert calls[1]["format"] == VIDEO_FORMAT_COMPAT and calls[1]["format_sort"] == ["+res"]


def test_limit_reaches_the_worker_and_asks_through_interactions(monkeypatch):
    from core import worker as worker_module

    asked = {}

    def ask(kind, **options):
        asked.update(options, kind=kind)
        return type("Outcome", (), {"accepted": True})()

    monkeypatch.setattr(worker_module, "request_interaction", ask)
    worker = worker_module.TranscriberWorker(print, print, print)
    worker.job_id = "job"
    assert worker._confirm_above_limit(480)
    assert asked["kind"] == "quality_above_limit" and asked["job_id"] == "job" and "480p" in asked["message"]
