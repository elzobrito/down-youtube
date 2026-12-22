"""Tests for app/files.py (contract §10.7 & §2.3–2.4)."""

from __future__ import annotations

from pathlib import Path

import pytest

from config import Config, DATA_DIR_ENV_VAR, IsolatedWriteError
from database import add_video, get_transcription, init_database, insert_job, save_transcription


@pytest.fixture
def iso_files(tmp_path, monkeypatch):
    iso = tmp_path / "iso_files"
    iso.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)
    Config._instance = None
    init_database()
    yield tmp_path, iso
    Config._instance = None


def test_control_delete_media_lists_transcriptions_requires_confirmation_keeps_texts(iso_files):
    """Contract §10.7: Deleting media lists all transcriptions using it, requires explicit
    confirmation with that list, deletes only the file, clears video media path, and keeps texts."""
    from app.files import (
        MediaConfirmationRequiredError,
        delete_media_file,
        find_transcriptions_using_media,
    )

    _tmp, iso = iso_files
    media = iso / "output" / "shared_audio.wav"
    media.parent.mkdir(parents=True, exist_ok=True)
    media.write_bytes(b"RIFF-audio-data")

    v1 = add_video("https://example.com/m1", title="Video 1", audio_path=str(media))
    t1 = save_transcription(v1, "texto 1 preservado", language="pt", model="small")
    t2 = save_transcription(v1, "texto 2 preservado", language="pt", model="medium")

    using = find_transcriptions_using_media(str(media))
    assert sorted(u["transcription_id"] for u in using) == sorted([t1, t2])

    # Without confirmation -> refused with list of affected transcriptions
    with pytest.raises(MediaConfirmationRequiredError) as exc_info:
        delete_media_file(str(media))
    assert sorted(u["transcription_id"] for u in exc_info.value.transcriptions) == sorted([t1, t2])
    assert media.exists()

    # Partial confirmation -> still refused
    with pytest.raises(MediaConfirmationRequiredError):
        delete_media_file(str(media), confirmed_transcription_ids=[t1])
    assert media.exists()

    # Exact confirmation -> file deleted, texts preserved, audio_path cleared
    res = delete_media_file(str(media), confirmed_transcription_ids=[t1, t2])
    assert res["deleted"] is True
    assert not media.exists()
    row1 = get_transcription(t1)
    row2 = get_transcription(t2)
    assert row1["full_text"] == "texto 1 preservado"
    assert row2["full_text"] == "texto 2 preservado"
    assert row1["audio_path"] is None


def test_control_delete_media_refused_for_queued_or_running_job_and_outside_isolated_root(iso_files):
    """Contract §10.7 & §2.3–2.4: Refuse deleting media used by queued/running jobs and
    refuse deleting any file outside YT_TRANSCRIBER_DATA_DIR."""
    from app.files import MediaInUseByJobError, delete_media_file

    tmp_path, iso = iso_files
    # 1. File outside isolated root MUST be refused before anything else
    outside = tmp_path / "outside_secret.mp4"
    outside.write_bytes(b"do-not-delete")
    with pytest.raises(IsolatedWriteError):
        delete_media_file(str(outside))
    assert outside.exists()

    # 2. File inside isolated root registered as media and referenced by queued job -> refused
    q_media = iso / "queued_file.mp4"
    q_media.write_bytes(b"queued-data")
    add_video(str(q_media), title="Queued Local", video_path=str(q_media))
    insert_job("job-q-media", "local", str(q_media), status="queued")
    with pytest.raises(MediaInUseByJobError) as exc_q:
        delete_media_file(str(q_media))
    assert "job-q-media" in exc_q.value.job_ids
    assert q_media.exists()

    # 3. File inside isolated root registered as media and referenced by running job -> refused
    r_media = iso / "running_file.mp4"
    r_media.write_bytes(b"running-data")
    add_video(str(r_media), title="Running Local", video_path=str(r_media))
    insert_job("job-r-media", "local", str(r_media), status="running")
    with pytest.raises(MediaInUseByJobError) as exc_r:
        delete_media_file(str(r_media))
    assert "job-r-media" in exc_r.value.job_ids
    assert r_media.exists()


def test_media_of_a_draft_or_with_a_stale_confirmation_is_kept(iso_files):
    """EV-969: a draft still needs its source, and a confirmation is only valid for the list that was shown,
    also when nobody uses the file any more."""
    from app.files import MediaConfirmationRequiredError, MediaInUseByJobError, delete_media_file

    _tmp, iso = iso_files
    media = iso / "draft.mp4"
    media.write_bytes(b"data")
    add_video(str(media), title="Local", video_path=str(media))
    insert_job("job-draft", "local", str(media), status="draft")
    with pytest.raises(MediaInUseByJobError) as exc:
        delete_media_file(str(media))
    assert exc.value.job_ids == ["job-draft"] and media.exists()

    other = iso / "alone.mp4"
    other.write_bytes(b"data")
    add_video("https://example.com/alone", title="Sem transcrição", video_path=str(other))
    with pytest.raises(MediaConfirmationRequiredError) as stale:
        delete_media_file(str(other), confirmed_transcription_ids=[99])
    assert stale.value.transcriptions == [] and other.exists()
    assert delete_media_file(str(other), confirmed_transcription_ids=[])["deleted"] and not other.exists()


def test_defect_r2_delete_media_refuses_sqlite_db_and_sidecars(iso_files):
    """EV-898 #1(a,b): delete_media_file MUST refuse the SQLite DB and its -wal/-shm/-journal
    sidecars even if registered in videos.audio_path, and never delete them."""
    from app.files import delete_media_file

    _tmp, _iso = iso_files
    db_path = Path(Config().db_path)
    assert db_path.exists()

    # Even if someone registers the DB path as audio_path, it must STILL be refused
    add_video("https://example.com/evil-db", title="Evil DB Ref", audio_path=str(db_path))

    with pytest.raises(ValueError):
        delete_media_file(str(db_path))
    assert db_path.exists(), "CRITICAL: delete_media_file deleted the SQLite database!"

    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(db_path) + suffix)
        sidecar.write_bytes(b"sidecar")
        with pytest.raises(ValueError):
            delete_media_file(str(sidecar))
        assert sidecar.exists(), f"delete_media_file deleted DB sidecar {sidecar.name}!"
        sidecar.unlink()


def test_defect_r2_delete_media_refuses_internal_unregistered_dir_and_symlink(iso_files):
    """EV-898 #1(a,b): delete_media_file MUST refuse unregistered files, internal files
    (backups, config, RAG DB/corpus/manifest/queue/lock, logs), directories, and symlinks to them."""
    from app.files import delete_media_file

    _tmp, iso = iso_files
    db_path = Path(Config().db_path)

    unregistered = iso / "output" / "random_note.txt"
    unregistered.parent.mkdir(parents=True, exist_ok=True)
    unregistered.write_text("do not delete", encoding="utf-8")

    bkp_file = iso / "backups" / "backup_1.db"
    bkp_file.parent.mkdir(parents=True, exist_ok=True)
    bkp_file.write_bytes(b"backup")

    cfg_file = iso / "config.json"
    cfg_file.write_text("{}", encoding="utf-8")

    rag_db = iso / "youtube_rag.sqlite"
    rag_db.write_bytes(b"rag")
    rag_doc = iso / "rag_corpus" / "t-1.md"
    rag_doc.parent.mkdir(parents=True, exist_ok=True)
    rag_doc.write_text("# doc", encoding="utf-8")
    rag_lock = iso / "rag_writer.lock"
    rag_lock.write_text("", encoding="utf-8")
    log_file = iso / "app.log"
    log_file.write_text("log", encoding="utf-8")

    subdir = iso / "output" / "folder_media"
    subdir.mkdir(parents=True, exist_ok=True)

    symlink_to_db = iso / "output" / "fake_audio.wav"
    symlink_to_db.symlink_to(db_path)
    add_video("https://example.com/sym-db", title="Symlink DB", audio_path=str(symlink_to_db))

    for p in (unregistered, bkp_file, cfg_file, rag_db, rag_doc, rag_lock, log_file, subdir, symlink_to_db):
        with pytest.raises(ValueError):
            delete_media_file(str(p))
        assert p.exists() or p.is_symlink(), f"Protected/unregistered target was deleted: {p}"
    assert db_path.exists()


def test_defect_r2_delete_media_refuses_active_link_job_and_result_video_id(iso_files):
    """EV-898 #1(c): delete_media_file MUST refuse deleting media when the owner video has a
    queued or running job of any kind: link (including equivalent URL) or result_video_id."""
    import sqlite3
    from app.files import MediaInUseByJobError, delete_media_file

    _tmp, iso = iso_files
    media1 = iso / "output" / "link_running.wav"
    media1.parent.mkdir(parents=True, exist_ok=True)
    media1.write_bytes(b"audio-link")

    vid1 = add_video(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        video_id="dQw4w9WgXcQ",
        title="Link Running Video",
        audio_path=str(media1),
        source_site="youtube",
    )
    # Equivalent short URL in a running job
    insert_job("job-link-run", "url", "https://youtu.be/dQw4w9WgXcQ", status="running")

    with pytest.raises(MediaInUseByJobError) as exc1:
        delete_media_file(str(media1))
    assert "job-link-run" in exc1.value.job_ids
    assert media1.exists()

    # Job linked via result_video_id (even with different input_value)
    media2 = iso / "output" / "res_vid_queued.mp4"
    media2.write_bytes(b"video-res")
    vid2 = add_video("https://example.com/other", title="Result Vid", video_path=str(media2))
    insert_job("job-res-vid", "url", "https://example.com/alias", status="queued")
    conn = sqlite3.connect(str(Config().db_path))
    conn.execute("UPDATE jobs SET result_video_id = ? WHERE id = 'job-res-vid'", (vid2,))
    conn.commit()
    conn.close()

    with pytest.raises(MediaInUseByJobError) as exc2:
        delete_media_file(str(media2))
    assert "job-res-vid" in exc2.value.job_ids
    assert media2.exists()


def test_defect_r2_delete_media_clears_video_refs_without_transcription_and_rolls_back_on_unlink_error(
    iso_files, monkeypatch
):
    """EV-898 #1(d,e):
    - Deleting media of a video with NO transcription clears audio_path/video_path in videos
      and clears media paths in history while preserving the history row.
    - If unlink fails, DB references are rolled back intact."""
    import sqlite3
    from app.files import delete_media_file
    from database import add_history

    _tmp, iso = iso_files
    media = iso / "output" / "no_trans_audio.wav"
    media.parent.mkdir(parents=True, exist_ok=True)
    media.write_bytes(b"audio-no-trans")

    vid = add_video("https://example.com/notrans", title="Sem Transcricao", audio_path=str(media))
    hid = add_history(vid, "sucesso", audio_path=str(media))

    # 1. Simulate unlink failure -> DB refs must remain intact (rolled back)
    orig_unlink = Path.unlink

    def _boom_unlink(self, *args, **kwargs):
        if self.resolve() == media.resolve():
            raise OSError("simulated unlink permission denied")
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _boom_unlink)
    with pytest.raises(OSError, match="simulated unlink permission denied"):
        delete_media_file(str(media))

    assert media.exists()
    conn = sqlite3.connect(str(Config().db_path))
    assert conn.execute("SELECT audio_path FROM videos WHERE id = ?", (vid,)).fetchone()[0] is not None
    assert conn.execute("SELECT audio_path FROM history WHERE id = ?", (hid,)).fetchone()[0] is not None
    conn.close()

    # 2. Real unlink -> file deleted, videos.audio_path cleared, history row kept with audio_path cleared
    monkeypatch.setattr(Path, "unlink", orig_unlink)
    res = delete_media_file(str(media))
    assert res["deleted"] is True
    assert not media.exists()

    conn = sqlite3.connect(str(Config().db_path))
    v_row = conn.execute("SELECT audio_path, video_path FROM videos WHERE id = ?", (vid,)).fetchone()
    h_row = conn.execute("SELECT id, status, audio_path, video_path FROM history WHERE id = ?", (hid,)).fetchone()
    conn.close()
    assert v_row == (None, None), f"videos refs not cleared without transcription: {v_row!r}"
    assert h_row is not None and h_row[1] == "sucesso" and h_row[2] is None and h_row[3] is None


def test_defect_r2_delete_history_only_media_refused_when_owner_video_has_running_link_job(iso_files):
    """Ajuste 3: When a video has new media in `videos` and old media ONLY in `history`
    (with the same video_id) and a running link job for that video, deleting the old
    history-only media MUST also be refused, without touching the new media."""
    from app.files import MediaInUseByJobError, delete_media_file, find_active_jobs_using_media
    from database import add_history

    _tmp, iso = iso_files
    old_media = iso / "output" / "old_hist_only.wav"
    new_media = iso / "output" / "new_current.wav"
    old_media.parent.mkdir(parents=True, exist_ok=True)
    old_media.write_bytes(b"old-audio")
    new_media.write_bytes(b"new-audio")

    vid = add_video(
        "https://www.youtube.com/watch?v=HistOwner01",
        video_id="HistOwner01",
        title="Video com midia antiga no historico",
        audio_path=str(new_media),
        source_site="youtube",
    )
    add_history(vid, "sucesso", audio_path=str(old_media))
    insert_job("job-hist-link-run", "url", "https://youtu.be/HistOwner01", status="running")

    # find_active_jobs_using_media must also detect the running link job via history.video_id
    assert "job-hist-link-run" in find_active_jobs_using_media(str(old_media))

    with pytest.raises(MediaInUseByJobError) as exc:
        delete_media_file(str(old_media))
    assert "job-hist-link-run" in exc.value.job_ids
    assert old_media.exists()
    assert new_media.exists()
