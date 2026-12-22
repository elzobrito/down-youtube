"""Tests for QT-04C: published & automatic captions (L-01, L-02, validation, comparison, Qt UI)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from config import DATA_DIR_ENV_VAR, Config
from test_download_pause import clips, env, files, finish, paused, site, status, until  # noqa: F401

try:
    from test_qt_shell import qt_app, window_factory  # noqa: F401
except pytest.skip.Exception:  # sem PySide6, só o teste de tela fica de fora
    @pytest.fixture
    def window_factory():
        pytest.skip("requer PySide6")


@pytest.fixture
def iso_cap(tmp_path, monkeypatch):
    from database import init_database

    iso = tmp_path / "iso_cap"
    iso.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    monkeypatch.setenv("HOME", str(iso))
    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)
    Config._instance = None
    init_database()
    yield tmp_path, iso
    Config._instance = None


SAMPLE_AUTHOR_VTT = """WEBVTT

00:00:00.000 --> 00:00:03.200
Olá pessoal, bem-vindos à aula de Python.

00:00:03.500 --> 00:00:07.000
Hoje vamos ver como funcionam geradores.
"""

SAMPLE_AUTO_VTT_ROLLING = """WEBVTT
Kind: captions
Language: pt

00:00:00.000 --> 00:00:02.000
olá pessoal<00:00:00.500><c> tudo bem</c>

00:00:02.000 --> 00:00:02.050
olá pessoal tudo bem

00:00:02.050 --> 00:00:04.500
olá pessoal tudo bem
hoje vamos estudar listas

00:00:04.500 --> 00:00:07.000
hoje vamos estudar listas
em python na prática
"""

SAMPLE_SRT = """1
00:00:00,000 --> 00:00:02,500
Primeira fala da aula.

2
00:00:02,800 --> 00:00:05,100
Segunda fala da aula.
"""

SAMPLE_JSON3 = json.dumps(
    {
        "events": [
            {"tStartMs": 0, "dDurationMs": 2200, "segs": [{"utf8": "Introdução "}, {"utf8": "ao SQLite."}]},
            {"tStartMs": 2500, "dDurationMs": 3000, "segs": [{"utf8": "Índices aceleram consultas."}]},
        ]
    }
)


# ---------------------------------------------------------------------------
# 1. Parsing, auto-caption deduplication, strict validation, SRT/VTT export
# ---------------------------------------------------------------------------


def test_parse_and_validate_vtt_srt_json3_and_export_segments():
    from app.captions import (
        format_segments_as_srt,
        format_segments_as_vtt,
        parse_caption_content,
        validate_caption_segments,
    )

    for raw, fmt in ((SAMPLE_AUTHOR_VTT, "vtt"), (SAMPLE_SRT, "srt"), (SAMPLE_JSON3, "json3")):
        segs = parse_caption_content(raw, fmt=fmt)
        text, valid_segs = validate_caption_segments(
            segs, requested_language="pt", actual_language="pt-BR", is_auto=False
        )
        assert len(valid_segs) == 2
        assert valid_segs[0]["start"] < valid_segs[1]["start"]
        assert text

        srt_out = format_segments_as_srt(valid_segs)
        vtt_out = format_segments_as_vtt(valid_segs)
        assert "00:00:00,000 -->" in srt_out
        assert vtt_out.startswith("WEBVTT")
        # Round-trip parse of exported SRT/VTT must remain valid
        rt_segs = parse_caption_content(vtt_out, fmt="vtt")
        assert len(rt_segs) == 2


def test_auto_caption_removes_rolling_line_repetitions():
    from core.captions import parse_caption_content, validate_caption_segments

    segs = parse_caption_content(SAMPLE_AUTO_VTT_ROLLING, fmt="vtt")
    text, clean_segs = validate_caption_segments(
        segs, requested_language="pt", actual_language="pt", is_auto=True
    )
    assert text.lower().count("olá pessoal tudo bem") == 1
    assert text.lower().count("hoje vamos estudar listas") == 1
    assert "em python na prática" in text.lower()
    assert len(clean_segs) == 3


def test_invalid_captions_are_strictly_rejected():
    from core.captions import CaptionValidationError, parse_caption_content, validate_caption_segments

    # 1. Empty caption
    with pytest.raises(CaptionValidationError, match="vazia|sem segmentos"):
        validate_caption_segments([], requested_language="pt", actual_language="pt")

    # 2. Only punctuation / no readable text
    with pytest.raises(CaptionValidationError, match="legível|texto"):
        validate_caption_segments(
            [{"start": 0.0, "end": 1.0, "text": "... --- !!!"}],
            requested_language="pt",
            actual_language="pt",
        )

    # 3. Wrong language (en when pt requested)
    segs = parse_caption_content(SAMPLE_AUTHOR_VTT, fmt="vtt")
    with pytest.raises(CaptionValidationError, match="Idioma"):
        validate_caption_segments(segs, requested_language="pt", actual_language="en")

    # 4. End <= start
    bad_dur = """WEBVTT

00:00:05.000 --> 00:00:02.000
Tempo invertido.
"""
    with pytest.raises(CaptionValidationError, match="Tempo final"):
        validate_caption_segments(
            parse_caption_content(bad_dur, fmt="vtt"),
            requested_language="pt",
            actual_language="pt",
        )

    # 5. Non-increasing start times
    non_inc = """WEBVTT

00:00:05.000 --> 00:00:07.000
Fala depois.

00:00:02.000 --> 00:00:04.000
Fala antes fora de ordem.
"""
    with pytest.raises(CaptionValidationError, match="não crescentes"):
        validate_caption_segments(
            parse_caption_content(non_inc, fmt="vtt"),
            requested_language="pt",
            actual_language="pt",
        )


def test_language_matching_and_selection():
    from core.captions import language_matches, select_best_language_key

    assert language_matches("pt", "pt-BR")
    assert language_matches("portuguese", "pt")
    assert language_matches("auto", "ja")
    assert not language_matches("pt", "en")
    assert not language_matches("pt", "")

    ordered = select_best_language_key(["en", "pt-PT", "pt", "pt-BR"], "pt-BR")
    assert ordered[0] == "pt-BR"
    assert "en" not in ordered


# ---------------------------------------------------------------------------
# 2. L-01 (five text_source choices) & L-02 (no media download without retention)
# ---------------------------------------------------------------------------


def _make_worker(options: dict, logs: list):
    from core.worker import TranscriberWorker

    w = TranscriberWorker(
        log_callback=logs.append,
        progress_callback=lambda *_: None,
        complete_callback=None,
    )
    w.contract_version = 2
    w.job_options = dict(options)
    return w


def _stub_whisper_pipeline(monkeypatch, iso: Path, whisper_text: str = "Texto transcrito pelo Whisper."):
    """Stub Downloader, AudioProcessor, and Transcriber to track calls without network/FFmpeg/Whisper."""
    from core.audio import AudioPreprocessResult, AudioProcessor
    from core.downloader import Downloader
    from core.transcriber import Transcriber

    calls = {"download_audio": 0, "download_video": 0, "transcribe": 0}

    def fake_dl_audio(self, url, output_dir, *a, **kw):
        calls["download_audio"] += 1
        wav = Path(output_dir) / "stub.wav"
        wav.write_bytes(b"RIFF0000WAVEfmt ")
        return str(wav), {"id": "vid123", "title": "Aula Teste", "uploader": "Canal", "duration": 10.0}

    def fake_dl_video(self, url, output_dir, *a, **kw):
        calls["download_video"] += 1
        mp4 = Path(output_dir) / "stub.mp4"
        mp4.write_bytes(b"FAKE-MP4")
        return str(mp4), {"id": "vid123", "title": "Aula Teste", "uploader": "Canal", "duration": 10.0}

    def fake_extract(self, video_path, output_dir):
        wav = Path(output_dir) / "stub.wav"
        wav.write_bytes(b"RIFF0000WAVEfmt ")
        return str(wav)

    def fake_norm(self, audio_path, output_dir):
        return audio_path

    def fake_prep(self, audio_path, preset, **kw):
        return AudioPreprocessResult(
            path=audio_path,
            requested_preset="off",
            applied_preset="off",
            filter_graph=None,
            fallback_reason=None,
            source_audio_hash="hash-src-1",
            audio_hash="hash-whisper-1",
        )

    def fake_transcribe(self, audio_path, output_dir, duration=None):
        calls["transcribe"] += 1
        txt = Path(output_dir) / "stub.txt"
        txt.write_text(whisper_text, encoding="utf-8")
        self.last_segments = [{"start": 0.0, "end": 4.0, "text": whisper_text}]
        return str(txt)

    monkeypatch.setattr(Downloader, "download_audio", fake_dl_audio)
    monkeypatch.setattr(Downloader, "download_video", fake_dl_video)
    monkeypatch.setattr(AudioProcessor, "extract_audio", fake_extract)
    monkeypatch.setattr(AudioProcessor, "normalize_audio", fake_norm)
    monkeypatch.setattr(AudioProcessor, "preprocess_for_asr", fake_prep)
    monkeypatch.setattr(Transcriber, "transcribe", fake_transcribe)
    return calls


def test_l01_and_l02_prefer_author_caption_saves_without_downloading_media(iso_cap, monkeypatch):
    from core.captions import CaptionFetchOutcome, CaptionResult
    from database import get_all_transcriptions, get_transcription

    _tmp, iso = iso_cap
    calls = _stub_whisper_pipeline(monkeypatch, iso)

    def fake_fetch(url, *, requested_language, allow_author, allow_auto, **kw):
        assert allow_author is True and allow_auto is False
        return CaptionFetchOutcome(
            caption=CaptionResult(
                source_kind="caption_author",
                source_language="pt-br",
                text="Olá pessoal, legenda publicada.",
                segments=[{"start": 0.0, "end": 3.0, "text": "Olá pessoal, legenda publicada."}],
                video_info={"id": "vid123", "title": "Aula Legenda", "uploader": "Prof", "duration": 10.0},
            ),
            video_info={"id": "vid123", "title": "Aula Legenda", "uploader": "Prof", "duration": 10.0},
        )

    monkeypatch.setattr("app.captions.fetch_and_validate_caption", fake_fetch)
    # Also ensure resolve_caption_for_url uses the patched default
    monkeypatch.setattr(
        "core.worker.resolve_caption_for_url",
        lambda url, **kw: __import__("app.captions", fromlist=["resolve_caption_for_url"]).resolve_caption_for_url(
            url, fetcher=fake_fetch, **kw
        ),
    )

    logs = []
    w = _make_worker(
        {
            "text_source": "prefer_author_caption",
            "caption_language": "pt",
            "language": "pt",
            "keep_audio": False,
            "keep_video": False,
            "streaming": False,
            "output_dir": str(iso / "out"),
        },
        logs,
    )
    res = w.processar_url("https://www.youtube.com/watch?v=vid12345678")
    assert res == "success"
    # L-02: Zero media downloaded and zero Whisper runs!
    assert calls["download_audio"] == 0
    assert calls["download_video"] == 0
    assert calls["transcribe"] == 0
    assert w._last_item_outcome == "caption"

    all_t = get_all_transcriptions()
    assert len(all_t) == 1
    full = get_transcription(all_t[0][0])
    assert full["source_kind"] == "caption_author"
    assert full["source_language"] == "pt-br"
    assert full["full_text"] == "Olá pessoal, legenda publicada."


def test_l02_caption_with_keep_video_downloads_media_but_skips_whisper(iso_cap, monkeypatch):
    from core.captions import CaptionFetchOutcome, CaptionResult
    from database import get_all_transcriptions, get_transcription

    _tmp, iso = iso_cap
    calls = _stub_whisper_pipeline(monkeypatch, iso)

    def fake_fetch(url, **kw):
        return CaptionFetchOutcome(
            caption=CaptionResult(
                source_kind="caption_auto",
                source_language="pt",
                text="Legenda automática limpa.",
                segments=[{"start": 0.0, "end": 2.5, "text": "Legenda automática limpa."}],
                video_info={"id": "vid123", "title": "Aula Retida", "duration": 10.0},
            ),
            video_info={"id": "vid123", "title": "Aula Retida", "duration": 10.0},
        )

    monkeypatch.setattr(
        "core.worker.resolve_caption_for_url",
        lambda url, **kw: __import__("app.captions", fromlist=["resolve_caption_for_url"]).resolve_caption_for_url(
            url, fetcher=fake_fetch, **kw
        ),
    )

    logs = []
    w = _make_worker(
        {
            "text_source": "prefer_any_caption",
            "caption_language": "pt",
            "language": "pt",
            "keep_audio": False,
            "keep_video": True,
            "streaming": False,
            "output_dir": str(iso / "out"),
        },
        logs,
    )
    res = w.processar_url("https://www.youtube.com/watch?v=vid12345678")
    assert res == "success"
    assert calls["download_video"] == 1
    assert calls["transcribe"] == 0
    t = get_transcription(get_all_transcriptions()[0][0])
    assert t["source_kind"] == "caption_auto"
    assert t["video_path"] is not None


def test_l01_whisper_mode_ignores_captions_and_runs_whisper(iso_cap, monkeypatch):
    _tmp, iso = iso_cap
    calls = _stub_whisper_pipeline(monkeypatch, iso)

    monkeypatch.setattr(
        "core.worker.resolve_caption_for_url",
        lambda *a, **kw: pytest.fail("Modo whisper não deve consultar legendas"),
    )

    logs = []
    w = _make_worker(
        {
            "text_source": "whisper",
            "language": "pt",
            "keep_audio": False,
            "keep_video": False,
            "streaming": False,
            "output_dir": str(iso / "out"),
        },
        logs,
    )
    res = w.processar_url("https://www.youtube.com/watch?v=vid12345678")
    assert res == "success"
    assert calls["download_audio"] == 1
    assert calls["transcribe"] == 1


def test_l01_prefer_author_falls_back_to_whisper_when_missing_or_invalid(iso_cap, monkeypatch):
    from core.captions import CaptionFetchOutcome
    from database import get_all_transcriptions, get_transcription

    _tmp, iso = iso_cap
    calls = _stub_whisper_pipeline(monkeypatch, iso)

    def fake_fetch(url, *, allow_author, allow_auto, **kw):
        assert allow_author is True and allow_auto is False
        return CaptionFetchOutcome(
            caption=None,
            video_info={"id": "vid123", "title": "Sem legenda autor"},
            reason="O vídeo não possui legenda publicada pelo autor.",
        )

    monkeypatch.setattr(
        "core.worker.resolve_caption_for_url",
        lambda url, **kw: __import__("app.captions", fromlist=["resolve_caption_for_url"]).resolve_caption_for_url(
            url, fetcher=fake_fetch, **kw
        ),
    )

    logs = []
    w = _make_worker(
        {
            "text_source": "prefer_author_caption",
            "caption_language": "pt",
            "language": "pt",
            "keep_audio": False,
            "keep_video": False,
            "streaming": False,
            "output_dir": str(iso / "out"),
        },
        logs,
    )
    res = w.processar_url("https://www.youtube.com/watch?v=vid12345678")
    assert res == "success"
    assert calls["transcribe"] == 1
    t = get_transcription(get_all_transcriptions()[0][0])
    assert t["source_kind"] == "whisper"


def test_l01_caption_only_skips_without_whisper_and_continues_batch(iso_cap, monkeypatch):
    from core.captions import CaptionFetchOutcome, CaptionResult
    from database import _connect, get_all_transcriptions

    _tmp, iso = iso_cap
    calls = _stub_whisper_pipeline(monkeypatch, iso)

    def fake_fetch(url, **kw):
        if "semlegenda" in url:
            return CaptionFetchOutcome(
                caption=None,
                video_info={"id": "no_cap_1", "title": "Vídeo Sem Legenda"},
                reason="Nenhuma legenda disponível no idioma solicitado (pt).",
            )
        return CaptionFetchOutcome(
            caption=CaptionResult(
                source_kind="caption_author",
                source_language="pt",
                text="Segunda aula com legenda válida.",
                segments=[{"start": 0.0, "end": 2.0, "text": "Segunda aula com legenda válida."}],
                video_info={"id": "has_cap_2", "title": "Vídeo Com Legenda"},
            ),
            video_info={"id": "has_cap_2", "title": "Vídeo Com Legenda"},
        )

    monkeypatch.setattr(
        "core.worker.resolve_caption_for_url",
        lambda url, **kw: __import__("app.captions", fromlist=["resolve_caption_for_url"]).resolve_caption_for_url(
            url, fetcher=fake_fetch, **kw
        ),
    )

    logs = []
    w = _make_worker(
        {
            "text_source": "caption_only",
            "caption_language": "pt",
            "language": "pt",
            "keep_audio": False,
            "keep_video": False,
            "streaming": False,
            "output_dir": str(iso / "out"),
        },
        logs,
    )
    summary = w.processar_lista(
        [
            "https://www.youtube.com/watch?v=semlegenda1",
            "https://www.youtube.com/watch?v=comlegenda2",
        ]
    )
    assert summary["skipped"] == 1
    assert summary["success"] == 1
    assert summary["failed"] == 0
    assert calls["download_audio"] == 0
    assert calls["transcribe"] == 0
    assert len(get_all_transcriptions()) == 1

    conn = _connect()
    try:
        hist = conn.execute("SELECT status, error_message FROM history ORDER BY id ASC").fetchall()
    finally:
        conn.close()
    assert hist[0][0] == "skipped_no_caption"
    assert "idioma" in (hist[0][1] or "").lower()
    assert hist[1][0] == "sucesso"


def test_l01_compare_saves_both_in_group_and_switching_effective_updates_search_and_rag(iso_cap, monkeypatch):
    from app.library import list_video_versions, switch_active_version
    from core.captions import CaptionFetchOutcome, CaptionResult
    from database import _connect, get_all_transcriptions, get_transcription, search_transcriptions

    _tmp, iso = iso_cap
    calls = _stub_whisper_pipeline(monkeypatch, iso, whisper_text="Versão exclusiva do Whisper alfa.")

    def fake_fetch(url, **kw):
        return CaptionFetchOutcome(
            caption=CaptionResult(
                source_kind="caption_author",
                source_language="pt",
                text="Versão exclusiva da Legenda beta.",
                segments=[{"start": 0.0, "end": 3.0, "text": "Versão exclusiva da Legenda beta."}],
                video_info={"id": "cmp123", "title": "Aula Comparação"},
            ),
            video_info={"id": "cmp123", "title": "Aula Comparação"},
        )

    monkeypatch.setattr(
        "core.worker.resolve_caption_for_url",
        lambda url, **kw: __import__("app.captions", fromlist=["resolve_caption_for_url"]).resolve_caption_for_url(
            url, fetcher=fake_fetch, **kw
        ),
    )

    logs = []
    w = _make_worker(
        {
            "text_source": "compare",
            "caption_language": "pt",
            "language": "pt",
            "keep_audio": False,
            "keep_video": False,
            "streaming": False,
            "output_dir": str(iso / "out"),
        },
        logs,
    )
    res = w.processar_url("https://www.youtube.com/watch?v=cmp12345678")
    assert res == "success"
    assert calls["transcribe"] == 1

    # Library & search must show ONLY the active version (Whisper)
    visible = get_all_transcriptions()
    assert len(visible) == 1
    whisper_id = visible[0][0]
    whisper_row = get_transcription(whisper_id)
    assert len(search_transcriptions("alfa")) == 1
    assert len(search_transcriptions("beta")) == 0

    versions = list_video_versions(video_id=whisper_row["video_id"])
    assert len(versions) == 2
    by_kind = {v["source_kind"]: v for v in versions}
    assert set(by_kind.keys()) == {"whisper", "caption_author"}
    assert by_kind["whisper"]["is_effective"] == 1
    assert by_kind["caption_author"]["is_effective"] == 0
    assert by_kind["whisper"]["comparison_group"] == by_kind["caption_author"]["comparison_group"]

    # Switch active version to caption_author -> search switches and RAG schedules without duplicate active indexing
    cap_id = by_kind["caption_author"]["id"]
    switch_active_version(cap_id)
    assert len(search_transcriptions("alfa")) == 0
    assert len(search_transcriptions("beta")) == 1

    conn = _connect()
    try:
        rag_rows = conn.execute(
            "SELECT transcription_id, op FROM rag_index_jobs ORDER BY id ASC"
        ).fetchall()
    finally:
        conn.close()
    # Whisper had initial index + forget on switch; caption had single index on switch (no duplicate)
    assert (whisper_id, "forget") in rag_rows
    assert rag_rows.count((cap_id, "index")) == 1


def test_l01_compare_without_caption_keeps_whisper_and_warns(iso_cap, monkeypatch):
    from core.captions import CaptionFetchOutcome
    from database import get_all_transcriptions, get_transcription

    _tmp, iso = iso_cap
    calls = _stub_whisper_pipeline(monkeypatch, iso, whisper_text="Apenas Whisper sem legenda.")

    def fake_fetch(url, **kw):
        return CaptionFetchOutcome(caption=None, reason="Sem legenda.")

    monkeypatch.setattr(
        "core.worker.resolve_caption_for_url",
        lambda url, **kw: __import__("app.captions", fromlist=["resolve_caption_for_url"]).resolve_caption_for_url(
            url, fetcher=fake_fetch, **kw
        ),
    )

    logs = []
    w = _make_worker(
        {
            "text_source": "compare",
            "caption_language": "pt",
            "language": "pt",
            "keep_audio": False,
            "keep_video": False,
            "streaming": False,
            "output_dir": str(iso / "out"),
        },
        logs,
    )
    assert w.processar_url("https://www.youtube.com/watch?v=nocap123456") == "success"
    assert calls["transcribe"] == 1
    assert any("Comparar" in ln and "indisponível" in ln for ln in logs)
    t = get_transcription(get_all_transcriptions()[0][0])
    assert t["source_kind"] == "whisper"
    assert t["comparison_group"] is None


def test_job_options_accepts_five_text_sources_and_caption_language_and_rejects_invalid():
    from app.captions import VALID_TEXT_SOURCES
    from app.job_options import JobOptionsError, validate_transcribe_options

    for ts in VALID_TEXT_SOURCES:
        out = validate_transcribe_options({"text_source": ts, "caption_language": "pt-BR"})
        assert out["text_source"] == ts
        assert out["caption_language"] == "pt-br"

    with pytest.raises(JobOptionsError):
        validate_transcribe_options({"text_source": "captions"})


def test_qt_new_transcription_exposes_five_text_sources_and_caption_language(window_factory, monkeypatch):
    from app.captions import TEXT_SOURCE_OPTIONS
    from gui_qt.navigation import PAGES
    from PySide6.QtWidgets import QApplication

    monkeypatch.setattr("gui_qt.pages.new_transcription.available_browsers", lambda: {})
    app = QApplication.instance()
    win = window_factory(PAGES)
    win.resize(1000, 650)
    win.show()
    page = win.navigate("new_transcription")
    app.processEvents()

    assert page.text_source.count() == len(TEXT_SOURCE_OPTIONS) == 5
    # Default is whisper -> caption_language hidden
    assert page.text_source.currentData() == "whisper"
    assert page.caption_language.isHidden()
    assert page.options()["text_source"] == "whisper"
    assert page.options()["caption_language"] is None

    # Switch to prefer_any_caption -> caption_language visible and included in frozen options
    idx = page.text_source.findData("prefer_any_caption")
    page.text_source.setCurrentIndex(idx)
    page.caption_language.setCurrentIndex(page.caption_language.findData("en"))
    app.processEvents()
    assert not page.caption_language.isHidden()
    opts = page.options()
    assert opts["text_source"] == "prefer_any_caption"
    assert opts["caption_language"] == "en"


def test_fetch_and_validate_skips_invalid_author_and_falls_back_to_valid_auto(monkeypatch):
    from core.captions import fetch_and_validate_caption

    bad_author_vtt = "WEBVTT\n\n00:00:05.000 --> 00:00:02.000\nTempo invertido.\n"

    def fake_subproc(op, url, ydl_opts, **kw):
        assert op == "fetch_captions"
        assert ydl_opts["skip_download"] is True
        return {
            "info": {"id": "abc12345678", "title": "Fallback Auto"},
            "candidates": [
                {"source_kind": "caption_author", "language": "pt", "ext": "vtt", "content": bad_author_vtt},
                {"source_kind": "caption_auto", "language": "pt", "ext": "vtt", "content": SAMPLE_AUTO_VTT_ROLLING},
            ],
            "reason": "",
        }

    monkeypatch.setattr("core.captions.run_ytdlp_subprocess", fake_subproc)
    out = fetch_and_validate_caption(
        "https://www.youtube.com/watch?v=abc12345678",
        requested_language="pt",
        allow_author=True,
        allow_auto=True,
    )
    assert out.caption is not None
    assert out.caption.source_kind == "caption_auto"
    assert out.caption.text.lower().count("olá pessoal tudo bem") == 1


def test_local_file_with_caption_only_skips_without_ffmpeg_or_whisper(iso_cap, monkeypatch):
    from database import _connect

    _tmp, iso = iso_cap
    local_mp4 = iso / "local_video.mp4"
    local_mp4.write_bytes(b"FAKE-LOCAL-VIDEO")

    logs = []
    w = _make_worker(
        {
            "text_source": "caption_only",
            "caption_language": "pt",
            "language": "pt",
            "output_dir": str(iso / "out"),
        },
        logs,
    )
    assert w.processar_arquivo_local(str(local_mp4)) == "skipped"
    assert w._last_item_outcome == "skipped_no_caption"
    conn = _connect()
    try:
        hist = conn.execute("SELECT status FROM history").fetchall()
    finally:
        conn.close()
    assert hist == [("skipped_no_caption",)]


def test_app_jobs_records_caption_and_skipped_no_caption_outcomes(iso_cap, monkeypatch):
    from app import jobs as jobs_mod
    from core.captions import CaptionFetchOutcome, CaptionResult

    _tmp, iso = iso_cap
    _stub_whisper_pipeline(monkeypatch, iso)

    def fake_fetch(url, **kw):
        if "withcap" in url:
            return CaptionFetchOutcome(
                caption=CaptionResult(
                    source_kind="caption_author",
                    source_language="pt",
                    text="Legenda via executor app.jobs.",
                    segments=[{"start": 0.0, "end": 2.0, "text": "Legenda via executor app.jobs."}],
                    video_info={"id": "jobcap1", "title": "Job Com Legenda"},
                ),
                video_info={"id": "jobcap1", "title": "Job Com Legenda"},
            )
        return CaptionFetchOutcome(
            caption=None,
            video_info={"id": "jobnocap2", "title": "Job Sem Legenda"},
            reason="Sem legenda disponível.",
        )

    monkeypatch.setattr(
        "core.worker.resolve_caption_for_url",
        lambda url, **kw: __import__("app.captions", fromlist=["resolve_caption_for_url"]).resolve_caption_for_url(
            url, fetcher=fake_fetch, **kw
        ),
    )

    jid_ok = jobs_mod.create_job(
        url="https://www.youtube.com/watch?v=withcap1234",
        options={
            "text_source": "prefer_author_caption",
            "caption_language": "pt",
            "language": "pt",
            "keep_audio": False,
            "keep_video": False,
            "output_dir": str(iso / "out"),
        },
        auto_start=True,
    )
    j_ok = jobs_mod.wait_job(jid_ok, timeout=20.0)
    assert j_ok.status == "done"
    assert j_ok.outcome == "caption"

    jid_skip = jobs_mod.create_job(
        url="https://www.youtube.com/watch?v=nocap567890",
        options={
            "text_source": "caption_only",
            "caption_language": "pt",
            "language": "pt",
            "keep_audio": False,
            "keep_video": False,
            "output_dir": str(iso / "out"),
        },
        auto_start=True,
    )
    j_skip = jobs_mod.wait_job(jid_skip, timeout=20.0)
    assert j_skip.status == "done"
    assert j_skip.outcome == "skipped_no_caption"
    jobs_mod.stop_worker_loop(timeout=5.0)


# ---------------------------------------------------------------------------
# Correções da revisão 1065
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cue", [
    "-00:00:02.000 --> 00:00:03.000\nSegunda fala.",
    "00:00:01.000 --> ERRO\nSegunda fala.",
    "00:00:01.000 --> 00:00:75.000\nSegunda fala.",
    "00:00:01.000 -> 00:00:02.000\nSegunda fala.",
    "Fala solta, sem tempo.",
])
@pytest.mark.parametrize("fmt", ["vtt", "srt"])
def test_one_bad_cue_rejects_the_whole_track(cue, fmt):
    from core.captions import CaptionValidationError, parse_caption_content

    good = "00:00:00.000 --> 00:00:01.000\nPrimeira fala.\n\n"
    with pytest.raises(CaptionValidationError):
        parse_caption_content(("WEBVTT\n\n" if fmt == "vtt" else "") + good + cue + "\n", fmt=fmt)
    with pytest.raises(CaptionValidationError):  # sem a linha vazia entre os trechos
        parse_caption_content(good.rstrip() + "\n" + "00:00:01.000 --> 00:00:02.000\nSegunda fala.\n", fmt=fmt)


@pytest.mark.parametrize("event", [
    {"tStartMs": "x", "dDurationMs": 1000}, {"dDurationMs": 1000}, {"tStartMs": 2000, "dDurationMs": "y"},
])
def test_json3_with_bad_time_is_rejected(event):
    from core.captions import CaptionValidationError, parse_caption_content

    good = {"tStartMs": 0, "dDurationMs": 1000, "segs": [{"utf8": "Primeira."}]}
    with pytest.raises(CaptionValidationError):
        parse_caption_content(json.dumps({"events": [good, {**event, "segs": [{"utf8": "Segunda."}]}]}), fmt="json3")
    # Eventos de janela e quebras de linha não têm fala e continuam aceitos.
    silent = {"events": [{"id": 1}, good, {"segs": [{"utf8": "\n"}]}]}
    assert len(parse_caption_content(json.dumps(silent), fmt="json3")) == 1


def test_comments_and_identifiers_do_not_swallow_a_cue():
    from core.captions import parse_caption_content

    raw = ("WEBVTT - aula\n\nNOTE comentário\nem duas linhas\n\nSTYLE\n::cue { color: red }\n\n"
           "Notebook\n00:01.000 --> 00:02.000 align:start\nUm.\n\n7\n00:02.000 --> 00:03.000\nDois.\n")
    assert [c["text"] for c in parse_caption_content(raw)] == ["Um.", "Dois."]


def test_blank_row_inside_a_youtube_cue_does_not_end_it():
    from core.captions import deduplicate_auto_segments, parse_caption_content

    raw = ("WEBVTT\nKind: captions\nLanguage: pt\n\n00:00:13.280 --> 00:00:15.590 align:start position:0%\n \n"
           "há<00:00:13.360><c> alguns anos</c>\n\n00:00:15.590 --> 00:00:15.600 align:start position:0%\n"
           "há alguns anos\n \n\n00:00:15.600 --> 00:00:18.470 align:start position:0%\nhá alguns anos\n"
           "entrei<00:00:16.600><c> em casa</c>\n\n00:00:30.000 --> 00:00:32.000\n \nsim\n")
    cues = parse_caption_content(raw)
    assert [c["text"] for c in cues] == ["há alguns anos", "há alguns anos", "há alguns anos\nentrei em casa", "sim"]
    clean = deduplicate_auto_segments(cues)
    assert [(c["start"], c["text"]) for c in clean] == [(13.28, "há alguns anos"), (15.6, "entrei em casa"), (30.0, "sim")]
    # SRT com espaço na linha que separa os trechos
    srt = "1\n00:00:00,000 --> 00:00:01,000\nUm.\n \n2\n00:00:01,000 --> 00:00:02,000\nDois.\n"
    assert [c["text"] for c in parse_caption_content(srt, fmt="srt")] == ["Um.", "Dois."]


def test_playlist_offered_as_caption_is_skipped(monkeypatch):
    import io
    from types import SimpleNamespace

    import yt_dlp

    from core import download_process

    entries = [{"ext": "vtt", "url": "http://x/lista", "protocol": "m3u8_native"}, {"ext": "vtt", "url": "http://x/pt"}]

    class Ydl:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def extract_info(self, url, download=False):
            return {"id": "a", "title": "Aula", "automatic_captions": {"pt": entries}}

        def urlopen(self, request):
            return io.BytesIO(request.url.encode())

    monkeypatch.setattr(yt_dlp, "YoutubeDL", Ydl)
    sent = []
    monkeypatch.setattr(download_process, "_child_emit", sent.append)
    request = {"op": "fetch_captions", "url": "http://x", "ydl_opts": {"caption_requested_language": "pt"}}
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(request).encode() + b"\n")))
    monkeypatch.setattr(download_process, "_start_parent_death_watcher", lambda: None)
    assert download_process._child_main() == 0
    assert [c["content"] for c in sent[-1]["info"]["candidates"]] == ["http://x/pt"]


def spoken(*cues):
    from core.captions import deduplicate_auto_segments

    return [c["text"] for c in deduplicate_auto_segments([{"start": a, "end": b, "text": t} for a, b, t in cues])]


def test_speech_repeated_after_a_pause_is_kept():
    talk = [(1, 2, "Sim."), (5, 6, "Você concorda com isso?"), (10, 11, "Sim.")]
    assert spoken(*talk) == ["Sim.", "Você concorda com isso?", "Sim."]
    assert spoken((1, 2, "Sim."), (10, 11, "Sim.")) == ["Sim.", "Sim."]
    assert spoken((1, 2, "Eu não"), (8, 9, "não sei")) == ["Eu não", "não sei"]


def test_speech_repeated_without_a_pause_is_kept():
    assert spoken((0, 1, "Sim."), (1, 2, "Pode?"), (2, 3, "Sim.")) == ["Sim.", "Pode?", "Sim."]
    assert spoken((0, 1, "Eu concordo"), (1, 2, "concordo com isso")) == ["Eu concordo", "concordo com isso"]
    assert spoken((0, 2, "Não!\nNão!")) == ["Não! Não!"]


def test_rolling_lines_are_still_removed():
    assert spoken((0, 2, "a um"), (2, 2.01, "a um"), (2.01, 4, "a um\nb dois"), (4, 4.01, "b dois"),
                  (4.01, 6, "b dois\nc três"), (6, 9, "c três")) == ["a um", "b dois", "c três"]
    assert spoken((0, 3, "a\nb\nc"), (3, 6, "b\nc\nd")) == ["a b c", "d"]
    assert spoken((0, 2, "olá pessoal"), (2, 4, "olá pessoal tudo bem")) == ["olá pessoal", "tudo bem"]


PAGE = (b'<html><head><title>Aula</title></head><body><video src="/clipe.mov">'
        b'<track kind="subtitles" src="/pt.vtt" srclang="pt"></video></body></html>')


def lesson(env, vtt=SAMPLE_AUTHOR_VTT):
    env.site.files = {"/aula.html": PAGE, "/pt.vtt": vtt.encode()}
    env.site.url = env.site.url.replace("clipe.mov", "aula.html")


def texts():
    from database import get_all_transcriptions, get_transcription

    return [get_transcription(row[0]) for row in get_all_transcriptions()]


@pytest.mark.parametrize("mode", ["caption_only", "prefer_author_caption", "prefer_any_caption"])
def test_resumed_download_still_uses_the_caption(env, mode):
    lesson(env)
    job = finish(env, paused(env, text_source=mode, caption_language="pt", keep_video=True))
    assert job.outcome == "caption" and not env.heard
    saved, = texts()
    assert saved["source_kind"] == "caption_author" and "geradores" in saved["full_text"]
    assert Path(saved["video_path"]).read_bytes() == env.site.data
    assert env.site.starts[-1] > 0  # continuou de onde parou


def test_resumed_comparison_still_carries_the_caption(env, monkeypatch):
    seen = []

    def transcription(worker, audio_path, *args, compare_caption=None, **kwargs):
        seen.append(compare_caption)
        worker._cleanup(audio_path, False)
        return "success"

    monkeypatch.setattr("core.worker.TranscriberWorker._run_transcription", transcription)
    lesson(env)
    finish(env, paused(env, text_source="compare", caption_language="pt", keep_video=True))
    assert [c.source_kind for c in seen] == ["caption_author"]


def test_resumed_download_without_caption_still_uses_whisper(env):
    lesson(env, "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nPrimeira.\n\n00:00:01.000 --> ERRO\nSegunda.\n")
    finish(env, paused(env, text_source="prefer_any_caption", caption_language="pt", keep_video=True))
    assert len(env.heard) == 1 and not texts()


@pytest.mark.parametrize("keep_audio", [False, True])
def test_video_without_sound_is_kept_with_its_caption(env, tmp_path, keep_audio):
    import subprocess

    from app import queue

    mute = tmp_path / "mudo.mov"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=10:d=2", "-an",
                    "-c:v", "mpeg4", str(mute)], check=True)
    lesson(env)
    env.site.files["/clipe.mov"] = mute.read_bytes()
    job_id = queue.add_item(env.site.url, status="queued", auto_start=True, options={
        "text_source": "caption_only", "caption_language": "pt", "keep_video": True, "keep_audio": keep_audio})
    until(lambda: status(job_id) in ("done", "failed"))
    from app import jobs

    job = jobs.get_job(job_id)
    assert (job.status, job.outcome) == ("done", "caption"), job.error_message
    saved, = texts()
    assert "geradores" in saved["full_text"] and Path(saved["video_path"]).is_file() and not saved["audio_path"]
    assert ("Áudio não guardado" in job.log_tail) == keep_audio and not list(env.out.glob("*.wav"))


@pytest.mark.parametrize("outcome, text", [
    ("skipped_no_caption", "sem legenda válida"), ("skipped_duplicate", "já existe na Biblioteca")])
def test_screen_tells_why_the_item_was_skipped(window_factory, monkeypatch, outcome, text):
    from types import SimpleNamespace

    from gui_qt.navigation import PAGES

    monkeypatch.setattr("gui_qt.pages.new_transcription.available_browsers", lambda: {})
    page = window_factory(PAGES).navigate("new_transcription")
    said = []
    monkeypatch.setattr(page.card.log, "add", lambda message, level: said.append(message))
    page._report(SimpleNamespace(id="x", status="done", outcome=outcome, error_message=None))
    assert len(said) == 1 and text in said[0]
    assert page.counts["skipped"] == 1
