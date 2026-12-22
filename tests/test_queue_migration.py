"""Tests for schema v4 migration, legacy queue/batch migration, and V-06 / loop resilience."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import app.jobs as jobs_mod
import database
from config import Config, DATA_DIR_ENV_VAR
from database import (
    MigrationBlockedError,
    SCHEMA_VERSION,
    SchemaReadOnlyError,
    add_history,
    add_video,
    get_history,
    init_database,
    restore_database_guarded,
    set_setting,
)


@pytest.fixture
def iso_db(tmp_path, monkeypatch):
    iso = tmp_path / "iso_mig"
    iso.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    Config._instance = None
    jobs_mod.stop_worker_loop(timeout=2.0)
    jobs_mod.set_process_function(None)
    yield tmp_path, iso
    jobs_mod.stop_worker_loop(timeout=2.0)
    jobs_mod.set_process_function(None)
    Config._instance = None


def _build_v3_legacy_db(db_path: Path) -> None:
    """Create a realistic schema v3 database with queue rows and legacy batch/url/local jobs."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT NOT NULL,
            video_id TEXT,
            title TEXT,
            channel TEXT,
            duration INTEGER,
            thumbnail_url TEXT,
            audio_path TEXT,
            video_path TEXT,
            source_site TEXT DEFAULT 'youtube',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE transcriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            full_text TEXT NOT NULL,
            segments_json TEXT,
            language TEXT DEFAULT 'pt',
            model TEXT,
            audio_hash TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            status TEXT NOT NULL,
            error_message TEXT,
            output_file TEXT,
            audio_path TEXT,
            video_path TEXT,
            processing_time_seconds REAL,
            processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT NOT NULL,
            priority INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending',
            retry_count INTEGER DEFAULT 0,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'queued',
            input_type TEXT NOT NULL,
            input_value TEXT NOT NULL,
            expanded_count INTEGER DEFAULT 0,
            progress_json TEXT,
            log_tail TEXT,
            error_message TEXT,
            result_transcription_id INTEGER,
            result_video_id INTEGER,
            result_json TEXT,
            worker_id TEXT,
            heartbeat_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            started_at TIMESTAMP,
            finished_at TIMESTAMP,
            options_json TEXT,
            log_position INTEGER,
            kind TEXT NOT NULL DEFAULT 'transcribe',
            contract_version INTEGER NOT NULL DEFAULT 1,
            executor_pid INTEGER,
            executor_started_at TEXT,
            cancel_requested_at TIMESTAMP
        );
        CREATE TABLE app_meta (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO app_meta (key, value) VALUES ('min_writer_schema', '3');
        CREATE UNIQUE INDEX idx_jobs_single_running ON jobs(status) WHERE status = 'running';
        PRAGMA user_version = 3;
        """
    )
    conn.commit()
    conn.close()


# ===========================================================================
# DEFECT TESTS (fail on pre-QT-02B snapshot by behavior, pass after QT-02B)
# ===========================================================================


def test_defect_legacy_queue_and_queued_batch_migrated_once_per_contract_table(iso_db):
    """Contract section 3 migration table:
    - queued batch migrated first (batch -> cancelled/migrated, items -> queued in order)
    - done/skipped queue rows NEVER migrated even if cited in a legacy batch
    - pending/failed queue rows -> draft; processing -> draft with interruption notice + on_duplicate=ask
    - duplicate URLs in queue become two distinct items
    - unreadable/empty batch -> failed with reason (does not crash opening)
    - failed/cancelled batch not recreated
    - legacy queue table preserved intact; pre-migration backup created once."""
    _tmp, iso = iso_db
    db_path = Path(Config().db_path)
    _build_v3_legacy_db(db_path)

    conn = sqlite3.connect(str(db_path))
    # Queue rows:
    # 1: pending, cited in batch
    # 2: done, ALSO cited in batch (must NOT migrate)
    # 3: skipped, ALSO cited in batch (must NOT migrate)
    # 4: pending, standalone
    # 5: failed (retry_count=2), standalone
    # 6: processing (interrupted), standalone
    # 7: pending, same URL as #4 (two requests -> two jobs)
    conn.execute("INSERT INTO queue (id, url, priority, status, retry_count, added_at) VALUES (1, 'https://example.com/b1', 0, 'pending', 1, '2026-01-01 10:00:00')")
    conn.execute("INSERT INTO queue (id, url, priority, status, retry_count, added_at) VALUES (2, 'https://example.com/done', 0, 'done', 0, '2026-01-01 10:01:00')")
    conn.execute("INSERT INTO queue (id, url, priority, status, retry_count, added_at) VALUES (3, 'https://example.com/skip', 0, 'skipped', 0, '2026-01-01 10:02:00')")
    conn.execute("INSERT INTO queue (id, url, priority, status, retry_count, added_at) VALUES (4, 'https://example.com/dup', 5, 'pending', 0, '2026-01-01 10:03:00')")
    conn.execute("INSERT INTO queue (id, url, priority, status, retry_count, added_at) VALUES (5, 'https://example.com/fail', 2, 'failed', 2, '2026-01-01 10:04:00')")
    conn.execute("INSERT INTO queue (id, url, priority, status, retry_count, added_at) VALUES (6, '/tmp/interrupted.wav', 1, 'processing', 0, '2026-01-01 10:05:00')")
    conn.execute("INSERT INTO queue (id, url, priority, status, retry_count, added_at) VALUES (7, 'https://example.com/dup', 0, 'pending', 0, '2026-01-01 10:06:00')")

    # Queued batch citing: q1, q1 (repeated!), q2 (done), q3 (skipped), missing q999, plain string URL, local path
    batch_payload = json.dumps([
        [1, "https://example.com/b1"],
        [1, "https://example.com/b1"],
        [2, "https://example.com/done"],
        [3, "https://example.com/skip"],
        [999, "https://example.com/missing-qid"],
        "https://example.com/plain-url",
        [None, "/tmp/local-in-batch.mp4", "local"],
    ])
    conn.execute(
        "INSERT INTO jobs (id, status, input_type, input_value, options_json, created_at) "
        "VALUES ('old-batch-1', 'queued', 'batch', ?, ?, '2026-01-01 10:00:00')",
        (batch_payload, json.dumps({"asr_audio_preprocess": "speech"})),
    )
    # Unreadable batch (invalid JSON) & empty batch
    conn.execute(
        "INSERT INTO jobs (id, status, input_type, input_value, created_at) "
        "VALUES ('bad-batch-json', 'queued', 'batch', '{not-json', '2026-01-01 10:01:00')"
    )
    conn.execute(
        "INSERT INTO jobs (id, status, input_type, input_value, created_at) "
        "VALUES ('bad-batch-empty', 'queued', 'batch', '[]', '2026-01-01 10:02:00')"
    )
    # Failed/cancelled legacy batches (must NOT be recreated)
    conn.execute(
        "INSERT INTO jobs (id, status, input_type, input_value, created_at) "
        "VALUES ('old-batch-failed', 'failed', 'batch', '[\"https://example.com/never\"]', '2026-01-01 09:00:00')"
    )
    # Existing standalone url job in queued
    conn.execute(
        "INSERT INTO jobs (id, status, input_type, input_value, created_at) "
        "VALUES ('legacy-url-1', 'queued', 'url', 'https://example.com/standalone', '2026-01-01 11:00:00')"
    )
    conn.commit()
    conn.close()

    ver = init_database()
    assert ver == database.SCHEMA_VERSION

    # Pre-migration backup was created once outside transaction
    backups = list((iso / "backups").glob(f"pre-migration-v3-to-v{database.SCHEMA_VERSION}-*.db"))
    assert len(backups) == 1

    # Re-opening does not repeat backup or recreate deleted items
    init_database()
    assert len(list((iso / "backups").glob(f"pre-migration-v3-to-v{database.SCHEMA_VERSION}-*.db"))) == 1

    # Check old batches
    old_b = jobs_mod.get_job("old-batch-1")
    assert old_b.status == "cancelled"
    assert old_b.outcome == "migrated"
    assert jobs_mod.get_job("bad-batch-json").status == "failed"
    assert jobs_mod.get_job("bad-batch-empty").status == "failed"
    assert jobs_mod.get_job("old-batch-failed").status == "failed"

    # Check migrated jobs from batch (4 valid items: q1 once, missing-qid, plain-url, local-in-batch)
    all_jobs = jobs_mod.list_jobs(limit=100)
    queued_from_batch = [j for j in all_jobs if j.batch_id is not None and j.status == "queued"]
    queued_from_batch.sort(key=lambda j: j.position or 0)
    assert [j.input_value for j in queued_from_batch] == [
        "https://example.com/b1",
        "https://example.com/missing-qid",
        "https://example.com/plain-url",
        "/tmp/local-in-batch.mp4",
    ]
    assert queued_from_batch[3].input_type == "local"
    assert queued_from_batch[0].options.get("asr_audio_preprocess") == "speech"
    assert queued_from_batch[0].contract_version == 1

    # Check done/skipped never migrated
    all_vals = [j.input_value for j in all_jobs if j.input_type != "batch"]
    assert "https://example.com/done" not in all_vals
    assert "https://example.com/skip" not in all_vals
    assert "https://example.com/never" not in all_vals

    # Check drafts from remaining queue rows (4, 5, 6, 7 ordered by priority DESC)
    drafts = [j for j in all_jobs if j.status == "draft"]
    drafts.sort(key=lambda j: j.position or 0)
    assert [j.legacy_queue_id for j in drafts] == [4, 5, 6, 7]
    # Duplicate URL (4 and 7) both migrated as distinct jobs
    assert sum(1 for j in drafts if j.input_value == "https://example.com/dup") == 2
    # Processing row (6) has interruption notice and on_duplicate='ask'
    proc_job = next(j for j in drafts if j.legacy_queue_id == 6)
    assert proc_job.options.get("on_duplicate") == "ask"
    assert proc_job.error_message and "interrompido" in proc_job.error_message.lower()
    # Failed row (5) preserved retry_count=2
    fail_job = next(j for j in drafts if j.legacy_queue_id == 5)
    assert fail_job.attempt == 2
    # Legacy standalone url job got a non-null position
    assert jobs_mod.get_job("legacy-url-1").position is not None

    # Removing a migrated item and calling init_database() again NEVER recreates it
    from app.queue import remove_item

    assert remove_item(drafts[0].id) is True
    init_database()
    after_ids = [j.legacy_queue_id for j in jobs_mod.list_jobs(limit=100) if j.status == "draft"]
    assert 4 not in after_ids

    # Legacy queue table was NOT deleted
    c = sqlite3.connect(str(db_path))
    assert c.execute("SELECT COUNT(*) FROM queue").fetchone()[0] == 7
    c.close()


def test_defect_v3_worker_loop_survives_7s_exclusive_lock_and_runs_once(iso_db):
    """_worker_loop must survive a >5s BEGIN EXCLUSIVE lock before claim, during run, and on finalize,
    without dying and executing each job exactly once."""
    init_database()
    db_path = Path(Config().db_path)

    executed = []
    finalize_gate = threading.Event()
    in_process = threading.Event()

    def proc_fn(job):
        executed.append(job.id)
        in_process.set()
        finalize_gate.wait(timeout=15.0)
        return {"status": "done", "expanded_count": 1}

    jobs_mod.set_process_function(proc_fn)
    # Start worker loop FIRST (idle), then hold BEGIN EXCLUSIVE for 6.5s (> 5s default SQLite timeout)
    jobs_mod.start_worker_loop()
    time.sleep(0.1)

    # 1. Hold BEGIN EXCLUSIVE for 6.5s while _worker_loop is polling claim_next_queued_job
    lock1 = sqlite3.connect(str(db_path), isolation_level=None)
    lock1.execute("BEGIN EXCLUSIVE")
    try:
        time.sleep(6.5)
        # Worker thread must STILL be alive!
        assert jobs_mod._worker_thread is not None and jobs_mod._worker_thread.is_alive()
    finally:
        lock1.execute("ROLLBACK")
        lock1.close()

    # Now enqueue job; the surviving worker loop must claim and run it
    jid = jobs_mod.create_job(path="/tmp/lock_resilient.wav", auto_start=False)

    # Wait until proc_fn is running
    assert in_process.wait(timeout=10.0), "Worker thread died during pre-claim lock"

    # 2. Hold BEGIN EXCLUSIVE for 6.2s WHILE finalizing
    lock2 = sqlite3.connect(str(db_path), isolation_level=None)
    lock2.execute("BEGIN EXCLUSIVE")
    finalize_gate.set()
    try:
        time.sleep(6.2)
    finally:
        lock2.execute("ROLLBACK")
        lock2.close()

    # Job must finalize cleanly as 'done' and have executed exactly ONCE
    deadline = time.monotonic() + 10.0
    final_job = None
    while time.monotonic() < deadline:
        final_job = jobs_mod.get_job(jid)
        if final_job and final_job.status == "done":
            break
        time.sleep(0.1)

    assert final_job is not None and final_job.status == "done"
    assert executed == [jid], f"Expected exactly 1 execution, got {executed}"
    assert jobs_mod._worker_thread is not None and jobs_mod._worker_thread.is_alive()


def test_defect_v06_cancel_during_transcription_does_not_record_error_in_history(iso_db, tmp_path, monkeypatch):
    """V-06: Cancelling during transcription must NOT record 'erro_transcricao' in history."""
    from core.worker import TranscriberWorker

    init_database()
    wav = tmp_path / "cancel_v06.wav"
    wav.write_bytes(b"RIFF" + b"\x00" * 40)
    vid = add_video(str(wav), title="cancel_v06")

    worker = TranscriberWorker(
        log_callback=lambda _m: None,
        progress_callback=lambda _p: None,
        complete_callback=lambda *_a, **_kw: None,
    )

    class FakeTranscriber:
        last_error = "Cancelled"
        last_segments = []
        backend = "CPU"

        def __init__(self, *a, **kw):
            pass

        def transcribe(self, *_a, **_kw):
            worker.cancelar()
            return None

    monkeypatch.setattr("core.worker.Transcriber", FakeTranscriber)
    monkeypatch.setattr("core.worker.AudioProcessor.get_wav_duration", lambda self, _p: 5.0)

    cfg = worker._get_current_config()
    res = worker._run_transcription(
        str(wav), str(tmp_path), vid, "hash123", time.perf_counter(), cfg
    )
    assert res == "cancelled"
    hist = get_history(limit=20)
    assert not any(h[3] == "erro_transcricao" for h in hist), f"Unexpected error history on cancel: {hist}"


# ===========================================================================
# NEW CONTRACT TESTS (schema v4 specifics)
# ===========================================================================


def test_new_v3_to_v4_blocks_on_live_executor_and_recovers_dead_expired(iso_db):
    """Passing from v3 -> v4 (where idx_jobs_single_running already exists) must explicitly check running jobs:
    - alive executor or valid heartbeat -> MigrationBlockedError + rollback (DB stays v3)
    - dead executor with expired heartbeat -> recovered before v4 completes."""
    _tmp, _iso = iso_db
    db_path = Path(Config().db_path)

    # Case 1: alive executor (current process) -> MigrationBlockedError
    _build_v3_legacy_db(db_path)
    pid, started = database.get_process_identity()
    old_hb = (datetime.now() - timedelta(seconds=600)).isoformat()
    c = sqlite3.connect(str(db_path))
    c.execute(
        "INSERT INTO jobs (id, status, input_type, input_value, heartbeat_at, executor_pid, executor_started_at) "
        "VALUES ('alive-v3', 'running', 'local', '/tmp/a.wav', ?, ?, ?)",
        (old_hb, pid, started),
    )
    c.commit()
    c.close()

    with pytest.raises(MigrationBlockedError):
        init_database()
    c = sqlite3.connect(str(db_path))
    assert c.execute("PRAGMA user_version").fetchone()[0] == 3
    c.close()

    # Case 2: dead executor with valid heartbeat -> MigrationBlockedError
    c = sqlite3.connect(str(db_path))
    c.execute(
        "UPDATE jobs SET executor_pid = 999999, executor_started_at = 'linux:dead:1', heartbeat_at = ? WHERE id = 'alive-v3'",
        (datetime.now().isoformat(),),
    )
    c.commit()
    c.close()
    with pytest.raises(MigrationBlockedError):
        init_database()

    # Case 3: dead executor with expired heartbeat -> recovered and migrated to v4
    c = sqlite3.connect(str(db_path))
    c.execute(
        "UPDATE jobs SET heartbeat_at = ? WHERE id = 'alive-v3'",
        (old_hb,),
    )
    c.commit()
    c.close()
    assert init_database() == database.SCHEMA_VERSION
    recovered = jobs_mod.get_job("alive-v3")
    assert recovered.status == "failed"


def test_new_v3_writer_refused_on_v4_db_and_min_writer_schema_raised(iso_db, monkeypatch):
    """Upgrading v3 -> v4 raises min_writer_schema from 3 to 4; a v3 app is refused write access."""
    _tmp, _iso = iso_db
    db_path = Path(Config().db_path)
    _build_v3_legacy_db(db_path)
    assert init_database() == database.SCHEMA_VERSION

    c = sqlite3.connect(str(db_path))
    mws = c.execute("SELECT value FROM app_meta WHERE key = 'min_writer_schema'").fetchone()[0]
    c.close()
    assert int(mws) == database.SCHEMA_VERSION

    # Simulate an older v3 program connecting to this v4 DB -> read-only, writes refused
    monkeypatch.setattr(database, "SCHEMA_VERSION", 3)
    with pytest.raises(SchemaReadOnlyError):
        set_setting("theme", "Dark (Custom)")


def test_new_restored_v3_backup_runs_queue_migration(iso_db, tmp_path):
    """Restoring a legacy v3 backup migrates its queue rows into v4 jobs."""
    init_database()
    bkp = tmp_path / "legacy_v3_bkp.db"
    _build_v3_legacy_db(bkp)
    c = sqlite3.connect(str(bkp))
    c.execute("INSERT INTO queue (id, url, priority, status) VALUES (10, 'https://example.com/from-bkp', 0, 'pending')")
    c.commit()
    c.close()

    restore_database_guarded(str(bkp))
    from app.queue import list_items

    items = list_items(statuses=("draft",), limit=50)
    assert any(j.input_value == "https://example.com/from-bkp" and j.legacy_queue_id == 10 for j in items)


def test_new_migration_interruption_mid_transaction_rolls_back_cleanly(iso_db, monkeypatch):
    """If an error interrupts migration mid-transaction, user_version and data roll back completely."""
    _tmp, _iso = iso_db
    db_path = Path(Config().db_path)
    _build_v3_legacy_db(db_path)
    c = sqlite3.connect(str(db_path))
    c.execute("INSERT INTO queue (id, url, status) VALUES (1, 'https://example.com/rb', 'pending')")
    c.commit()
    c.close()

    orig_mig = database._migrate_legacy_queue_and_batches

    def boom(cursor):
        orig_mig(cursor)
        raise RuntimeError("Simulated crash mid-migration")

    monkeypatch.setattr(database, "_migrate_legacy_queue_and_batches", boom)
    with pytest.raises(RuntimeError, match="Simulated crash"):
        init_database()

    # Rolled back: still v3, no partial v4 jobs
    c = sqlite3.connect(str(db_path))
    assert c.execute("PRAGMA user_version").fetchone()[0] == 3
    assert c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    c.close()

    # Next attempt succeeds cleanly
    monkeypatch.setattr(database, "_migrate_legacy_queue_and_batches", orig_mig)
    assert init_database() == database.SCHEMA_VERSION
    from app.queue import list_items

    assert [j.input_value for j in list_items(statuses=("draft",), limit=20)] == ["https://example.com/rb"]


def test_defect_blocked_migration_does_not_accumulate_pre_migration_backups(iso_db):
    """EV-873 #8: Repeated openings blocked by MigrationBlockedError must NOT create
    duplicate pre-migration backup files."""
    _tmp, iso = iso_db
    db_path = Path(Config().db_path)
    _build_v3_legacy_db(db_path)
    pid, started = database.get_process_identity()
    c = sqlite3.connect(str(db_path))
    c.execute(
        "INSERT INTO jobs (id, status, input_type, input_value, heartbeat_at, executor_pid, executor_started_at) "
        "VALUES ('blk-1', 'running', 'local', '/tmp/b.wav', ?, ?, ?)",
        (datetime.now().isoformat(), pid, started),
    )
    c.commit()
    c.close()

    for _ in range(5):
        with pytest.raises(MigrationBlockedError):
            init_database()

    backups = list((iso / "backups").glob("pre-migration-*.db")) if (iso / "backups").exists() else []
    assert backups == [], f"Blocked migrations accumulated {len(backups)} backups: {backups}"


def test_defect_finalize_keeps_retrying_beyond_short_busy_window_without_losing_result(iso_db, monkeypatch):
    """EV-873 #9: If SQLite stays locked past a short busy timeout during finalization,
    the worker keeps retrying until the lock clears (while app is alive) so the result is never lost
    and the job never stays stuck in 'running'."""
    init_database()
    attempts = {"n": 0}
    orig_finalize = jobs_mod.finalize_job

    def flaky_finalize(*args, **kwargs):
        attempts["n"] += 1
        if attempts["n"] <= 4:
            raise sqlite3.OperationalError("database is locked")
        return orig_finalize(*args, **kwargs)

    # Verify _retry_on_sqlite_busy is called with max_wait_seconds=None on finalize
    seen_max_waits = []
    orig_retry = jobs_mod._retry_on_sqlite_busy

    def spy_retry(fn, *, max_wait_seconds=30.0, respect_stop=False):
        seen_max_waits.append(max_wait_seconds)
        return orig_retry(fn, max_wait_seconds=max_wait_seconds, respect_stop=respect_stop)

    monkeypatch.setattr(jobs_mod, "finalize_job", flaky_finalize)
    monkeypatch.setattr(jobs_mod, "_retry_on_sqlite_busy", spy_retry)
    jobs_mod.set_process_function(lambda job: {"status": "done", "outcome": "transcribed", "expanded_count": 1})

    jid = jobs_mod.create_job(path="/tmp/fin_retry.wav", auto_start=False)
    jobs_mod._run_one_job(jid)

    final = jobs_mod.get_job(jid)
    assert final.status == "done"
    assert attempts["n"] == 5
    assert None in seen_max_waits, f"finalize_job must retry without fixed 30s cutoff while app is alive: {seen_max_waits}"


@pytest.mark.parametrize("schema_ver", [1, 2, 3])
def test_defect_blocked_migration_generates_zero_backups_on_schemas_1_2_and_3(iso_db, schema_ver):
    """EV-876 #3: Five blocked openings generate ZERO pre-migration backups on schemas 1, 2, and 3
    (schema 1 & 2 lack executor_pid/executor_started_at). Once unblocked, migration generates exactly ONE backup."""
    _tmp, iso = iso_db
    db_path = Path(Config().db_path)
    if db_path.exists():
        db_path.unlink()
    bkp_dir = iso / "backups"
    if bkp_dir.exists():
        import shutil
        shutil.rmtree(bkp_dir)

    conn = sqlite3.connect(str(db_path))
    if schema_ver in (1, 2):
        # Schema 1 & 2 do NOT have executor_pid or executor_started_at
        conn.executescript(
            f"""
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE videos (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL, video_id TEXT, title TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE transcriptions (id INTEGER PRIMARY KEY AUTOINCREMENT, video_id INTEGER NOT NULL, full_text TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE history (id INTEGER PRIMARY KEY AUTOINCREMENT, video_id INTEGER NOT NULL, status TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE queue (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL, priority INTEGER DEFAULT 0, status TEXT DEFAULT 'pending', retry_count INTEGER DEFAULT 0, added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'queued',
                input_type TEXT NOT NULL,
                input_value TEXT NOT NULL,
                expanded_count INTEGER DEFAULT 0,
                progress_json TEXT,
                log_tail TEXT,
                error_message TEXT,
                result_transcription_id INTEGER,
                result_video_id INTEGER,
                result_json TEXT,
                worker_id TEXT,
                heartbeat_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                started_at TIMESTAMP,
                finished_at TIMESTAMP
            );
            PRAGMA user_version = {schema_ver};
            """
        )
        conn.execute(
            "INSERT INTO jobs (id, status, input_type, input_value, heartbeat_at) "
            "VALUES ('blk-legacy', 'running', 'local', '/tmp/x.wav', ?)",
            (datetime.now().isoformat(),),
        )
    else:
        conn.close()
        _build_v3_legacy_db(db_path)
        conn = sqlite3.connect(str(db_path))
        pid, started = database.get_process_identity()
        conn.execute(
            "INSERT INTO jobs (id, status, input_type, input_value, heartbeat_at, executor_pid, executor_started_at) "
            "VALUES ('blk-legacy', 'running', 'local', '/tmp/x.wav', ?, ?, ?)",
            (datetime.now().isoformat(), pid, started),
        )
    conn.commit()
    conn.close()

    for _ in range(5):
        with pytest.raises(MigrationBlockedError):
            init_database()

    backups_blocked = list(bkp_dir.glob("pre-migration-*.db")) if bkp_dir.exists() else []
    assert backups_blocked == [], f"Schema v{schema_ver} generated {len(backups_blocked)} backups while blocked"

    # Now unblock (expired heartbeat + dead executor if v3) -> migration generates EXACTLY 1 backup
    old_hb = (datetime.now() - timedelta(seconds=600)).isoformat()
    conn = sqlite3.connect(str(db_path))
    if schema_ver == 3:
        conn.execute(
            "UPDATE jobs SET heartbeat_at = ?, executor_pid = 999999, executor_started_at = 'linux:dead:1' WHERE id = 'blk-legacy'",
            (old_hb,),
        )
    else:
        conn.execute("UPDATE jobs SET heartbeat_at = ? WHERE id = 'blk-legacy'", (old_hb,))
    conn.commit()
    conn.close()

    assert init_database() == database.SCHEMA_VERSION
    backups_after = list(bkp_dir.glob("pre-migration-*.db"))
    assert len(backups_after) == 1, f"Schema v{schema_ver} expected 1 backup after allowed migration, got {len(backups_after)}"


