"""Tests for app/history.py (contract §9, V-10, 10k pagination, conversions, reprocess)."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from config import Config, DATA_DIR_ENV_VAR
from database import add_history, add_video, get_history, init_database


@pytest.fixture
def iso_hist(tmp_path, monkeypatch):
    iso = tmp_path / "iso_hist"
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)
    Config._instance = None
    init_database()
    yield tmp_path, iso
    Config._instance = None


def test_defect_v10_history_pagination_10000_records_total_filters_and_timing(iso_hist):
    """V-10: Paginated history over 10,000 records returns exact total, filters by
    operation/status, has no holes/duplicates, and executes quickly."""
    from app.history import list_history

    db_path = Path(Config().db_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("BEGIN")
    conn.execute("INSERT INTO videos (id, url, title) VALUES (1, 'https://example.com/h', 'Video H')")
    conn.executemany(
        "INSERT INTO history (id, video_id, status, operation, input_path, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (
                i,
                1 if i % 2 == 0 else None,
                "sucesso" if i % 3 != 0 else "erro_conversao",
                "transcribe" if i % 2 == 0 else "convert",
                None if i % 2 == 0 else f"/tmp/conv_{i}.mp4",
                f"2026-01-01 00:{(i // 60) % 60:02d}:{i % 60:02d}",
            )
            for i in range(1, 10001)
        ],
    )
    conn.commit()
    conn.close()

    t0 = time.perf_counter()
    p0 = list_history(limit=50, offset=0)
    page0_ms = (time.perf_counter() - t0) * 1000.0
    p1 = list_history(limit=50, offset=50)

    assert p0["total"] == 10000
    assert len(p0["items"]) == 50
    assert set(x["id"] for x in p0["items"]).isdisjoint(set(x["id"] for x in p1["items"]))

    seen = []
    for off in range(0, 500, 50):
        pg = list_history(limit=50, offset=off)
        seen.extend(x["id"] for x in pg["items"])
    assert len(seen) == 500 and len(set(seen)) == 500

    # Filters
    conv_page = list_history(operation="convert", limit=50)
    assert conv_page["total"] == 5000
    assert all(x["operation"] == "convert" for x in conv_page["items"])

    err_page = list_history(operation="convert", status="erro_conversao", limit=50)
    assert err_page["total"] > 0
    assert all(x["status"] == "erro_conversao" and x["operation"] == "convert" for x in err_page["items"])
    assert page0_ms < 2000.0, f"10k history page took {page0_ms:.1f}ms"


def test_control_conversion_history_no_videos_transcriptions_rag_and_filename_title(iso_hist):
    """Contract §9.1–9.2: Conversion records history without touching videos, transcriptions,
    or RAG; title falls back to input filename; get_history() preserves 8-tuple shape."""
    from app.history import list_history, record_conversion_history

    tmp_path, _iso = iso_hist
    in_file = tmp_path / "palestra_gravada.mkv"
    in_file.write_bytes(b"fake-mkv")

    hid = record_conversion_history(
        input_path=str(in_file),
        output_file=str(tmp_path / "palestra_gravada.mp3"),
        status="sucesso",
        job_id="job-conv-1",
        processing_time_seconds=4.2,
        details={"profile": "mp3_192k", "codec": "mp3", "size_bytes": 12345},
    )
    assert hid > 0

    conn = sqlite3.connect(str(Config().db_path))
    assert conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM transcriptions").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM rag_index_jobs").fetchone()[0] == 0
    conn.close()

    # Service view
    page = list_history(operation="convert")
    assert page["total"] == 1
    item = page["items"][0]
    assert item["title"] == "palestra_gravada.mkv"
    assert item["details"]["profile"] == "mp3_192k"

    # Legacy get_history() 8-tuple compatibility for gui/tabs/history_tab.py
    tuples = get_history(limit=10)
    assert len(tuples) == 1
    assert len(tuples[0]) == 8
    assert tuples[0][2] == "palestra_gravada.mkv"


def test_control_clear_history_preserves_media_and_reprocess_three_cases(iso_hist):
    """Contract §9.3–9.4: clear_history never deletes media; build_reprocess_request handles
    link, local file, conversion (same profile + rename), and unavailable cases."""
    from app.history import (
        build_reprocess_request,
        clear_history_records,
        list_history,
        record_conversion_history,
    )

    tmp_path, _iso = iso_hist
    media_local = tmp_path / "local_audio.wav"
    media_local.write_bytes(b"RIFF")
    media_conv = tmp_path / "video_src.mp4"
    media_conv.write_bytes(b"MP4")

    # 1. Link transcription
    v_link = add_video("https://www.youtube.com/watch?v=reproc1", title="Link Video")
    h_link = add_history(v_link, "sucesso", audio_path=str(media_local))
    req_link = build_reprocess_request(h_link)
    assert req_link["available"] is True
    assert req_link["operation"] == "transcribe"
    assert req_link["input_type"] == "url"
    assert req_link["url"] == "https://www.youtube.com/watch?v=reproc1"

    # 2. Local file transcription
    v_loc = add_video(str(media_local), title="Local Audio")
    h_loc = add_history(v_loc, "sucesso", input_path=str(media_local))
    req_loc = build_reprocess_request(h_loc)
    assert req_loc["available"] is True
    assert req_loc["operation"] == "transcribe"
    assert req_loc["input_type"] == "local"
    assert req_loc["input_path"] == str(media_local)

    # 3. Conversion (same profile + new output name)
    h_conv = record_conversion_history(
        input_path=str(media_conv),
        status="sucesso",
        details={"profile": "aac_256k"},
    )
    req_conv = build_reprocess_request(h_conv)
    assert req_conv["available"] is True
    assert req_conv["operation"] == "convert"
    assert req_conv["profile"] == "aac_256k"
    assert req_conv["on_collision"] == "rename"

    # 4. Unavailable (missing file & no remote link)
    h_missing = record_conversion_history(
        input_path=str(tmp_path / "does_not_exist.mp4"),
        status="erro_conversao",
    )
    req_miss = build_reprocess_request(h_missing)
    assert req_miss["available"] is False
    assert req_miss["status"] == "indisponível"
    assert req_miss["reason"]

    # 5. Clear history removes rows ONLY; media files remain intact on disk
    clear_history_records()
    assert list_history()["total"] == 0
    assert media_local.exists()
    assert media_conv.exists()
