"""Unit tests for app.jobs store and queue (no network)."""

import time
from pathlib import Path

import pytest

from app import jobs as jobs_mod
from app.jobs import cancel_job, create_job, get_job, list_jobs, set_process_function, wait_job
from database import init_database
from config import Config


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    """Point app DB at a temp file for each test."""
    db = tmp_path / "test.db"
    cfg = Config()
    monkeypatch.setattr(cfg, "db_path", db)
    monkeypatch.setattr(cfg, "data_dir", tmp_path)
    # Reset Config singleton paths if re-read
    Config._instance = cfg
    init_database()
    set_process_function(None)
    jobs_mod.stop_worker_loop(timeout=1.0)
    yield
    jobs_mod.stop_worker_loop(timeout=1.0)
    set_process_function(None)


def test_create_and_get_job_queued_then_done():
    def fake_process(job):
        time.sleep(0.05)
        return {"status": "done", "expanded_count": 1, "result_transcription_id": 42}

    set_process_function(fake_process)
    jid = create_job(url="https://example.com/v/1", auto_start=True)
    job = wait_job(jid, timeout=5.0)
    assert job.status == "done"
    assert job.input_type == "url"
    assert job.result_transcription_id == 42
    assert "Job started" in (job.log_tail or "") or job.log_tail is not None


def test_cancel_queued_job():
    set_process_function(lambda job: time.sleep(10) or {"status": "done"})
    # Create without starting so it stays queued
    jid = create_job(url="https://example.com/a", auto_start=False)
    assert get_job(jid).status == "queued"
    assert cancel_job(jid) is True
    assert get_job(jid).status == "cancelled"


def test_list_jobs_filter():
    set_process_function(lambda job: {"status": "done"})
    j1 = create_job(url="https://example.com/1", auto_start=True)
    wait_job(j1, timeout=5)
    # auto_start=False does not stop the previous worker from taking j2.
    jobs_mod.stop_worker_loop()
    j2 = create_job(path="/tmp/x.mp3", auto_start=False)
    done = list_jobs(status="done")
    queued = list_jobs(status="queued")
    assert any(j.id == j1 for j in done)
    assert any(j.id == j2 for j in queued)
    reader = jobs_mod.JobLogReader()
    assert reader.read(next(j for j in done if j.id == j1)).lines[-1] == "Job finished: done"
    assert reader.read(next(j for j in queued if j.id == j2)).lines == ()


def test_create_requires_url_or_path():
    with pytest.raises(ValueError):
        create_job()
    with pytest.raises(ValueError):
        create_job(url="http://a", path="/tmp/b")


def test_job_freezes_asr_preprocess_snapshot(monkeypatch):
    from database import set_setting
    from app.jobs import create_batch_job

    set_setting("asr_audio_preprocess", "speech")
    jid = create_job(url="https://example.com/snap", auto_start=False)
    job = get_job(jid)
    assert job.options is not None
    assert job.options.get("asr_audio_preprocess") == "speech"

    # Changing settings after create must not alter the frozen snapshot
    set_setting("asr_audio_preprocess", "light")
    job2 = get_job(jid)
    assert job2.options.get("asr_audio_preprocess") == "speech"

    batch_id = create_batch_job(
        ["https://example.com/a", "https://example.com/b"],
        auto_start=False,
    )
    batch = get_job(batch_id)
    assert batch.options.get("asr_audio_preprocess") == "light"


def test_legacy_job_without_options_defaults_off():
    from database import insert_job

    insert_job("legacy-no-opts", "url", "https://example.com/legacy", status="queued")
    job = get_job("legacy-no-opts")
    assert job.options == {"asr_audio_preprocess": "off"}


def test_update_progress_merges_by_stage():
    from app.jobs import create_job, get_job, update_progress

    set_process_function(lambda job: time.sleep(0.2) or {"status": "done"})
    jid = create_job(url="https://example.com/p", auto_start=False)
    update_progress(jid, {"stage": "download", "percent": 40, "speed": "1M"})
    update_progress(jid, {"stage": "transcription", "percent": 10})
    update_progress(jid, {"stage": "download", "percent": 100})
    job = get_job(jid)
    assert job.progress is not None
    by = job.progress.get("by_stage") or {}
    assert by["download"]["percent"] == 100
    assert by["transcription"]["percent"] == 10


def test_orphan_running_failed_on_startup_then_queued_runs():
    """Restart recovery: orphan running → failed; next queued processes."""
    from app.jobs import get_job, reconcile_jobs_on_startup, start_worker_loop, wait_job
    from database import insert_job, update_job_fields

    orphan = "orphan-running-1"
    insert_job(orphan, "url", "https://example.com/orphan", status="queued")
    update_job_fields(orphan, status="running")

    next_id = create_job(url="https://example.com/next", auto_start=False)
    seen = []

    def process(job):
        seen.append(job.id)
        return {"status": "done", "expanded_count": 1, "result_transcription_id": 7}

    set_process_function(process)
    failed = reconcile_jobs_on_startup()
    assert orphan in failed
    assert get_job(orphan).status == "failed"
    assert "interrupt" in (get_job(orphan).error_message or "").lower() or "restart" in (
        get_job(orphan).error_message or ""
    ).lower()

    start_worker_loop()
    job = wait_job(next_id, timeout=5.0)
    assert job.status == "done"
    assert next_id in seen
    assert orphan not in seen


def test_claim_queued_is_atomic():
    from database import claim_next_queued_job, get_job_row, insert_job

    insert_job("j-atomic-1", "url", "https://example.com/a", status="queued")
    a = claim_next_queued_job(worker_id="worker-a")
    b = claim_next_queued_job(worker_id="worker-b")
    assert a == "j-atomic-1"
    assert b is None
    row = get_job_row("j-atomic-1")
    assert row[14] == "worker-a"
    assert row[15] is not None


def test_fresh_job_lease_survives_second_startup():
    from app.jobs import get_job, reconcile_jobs_on_startup
    from database import claim_next_queued_job, insert_job

    insert_job("live-job", "url", "https://example.com/live", status="queued")
    assert claim_next_queued_job(worker_id="worker-a") == "live-job"
    assert reconcile_jobs_on_startup(stale_after_seconds=60) == []
    assert get_job("live-job").status == "running"


def test_expired_job_lease_is_recovered():
    from datetime import datetime, timedelta

    from app.jobs import get_job, reconcile_jobs_on_startup
    from database import claim_next_queued_job, insert_job, update_job_fields

    insert_job("stale-job", "url", "https://example.com/stale", status="queued")
    assert claim_next_queued_job(worker_id="worker-old") == "stale-job"
    update_job_fields(
        "stale-job",
        heartbeat_at=datetime.now() - timedelta(seconds=300),
        executor_pid=99999999,
        executor_started_at="linux:dead-boot:0",
    )
    failed = reconcile_jobs_on_startup(stale_after_seconds=60)
    assert failed == ["stale-job"]
    assert get_job("stale-job").status == "failed"


def test_heartbeat_update_is_owner_scoped():
    from database import (
        claim_next_queued_job,
        get_job_row,
        insert_job,
        touch_job_heartbeat,
    )

    insert_job("owned-job", "url", "https://example.com/owned", status="queued")
    assert claim_next_queued_job(worker_id="worker-a") == "owned-job"
    before = get_job_row("owned-job")[15]
    assert touch_job_heartbeat("owned-job", "worker-b") is False
    assert get_job_row("owned-job")[15] == before
    assert touch_job_heartbeat("owned-job", "worker-a") is True


def test_get_job_and_list_jobs_no_ddl_insert_or_write_after_bootstrap(monkeypatch):
    import database

    jid = create_job(url="https://example.com/sql-trace", auto_start=False)
    orig_connect = database._connect
    sql_verbs = []

    def traced_connect():
        conn = orig_connect()
        conn.set_trace_callback(
            lambda s: sql_verbs.append(s.strip().split()[0].upper()) if s.strip() else None
        )
        return conn

    monkeypatch.setattr(database, "_connect", traced_connect)
    forbidden = {"CREATE", "ALTER", "DROP", "INSERT", "UPDATE", "DELETE", "BEGIN", "COMMIT"}

    sql_verbs.clear()
    job = get_job(jid)
    assert job is not None
    assert len(sql_verbs) == 2
    assert set(sql_verbs) == {"PRAGMA", "SELECT"}
    assert not (set(sql_verbs) & forbidden)

    sql_verbs.clear()
    rows = list_jobs()
    assert any(j.id == jid for j in rows)
    assert len(sql_verbs) == 2
    assert set(sql_verbs) == {"PRAGMA", "SELECT"}
    assert not (set(sql_verbs) & forbidden)


def test_read_completes_before_300ms_begin_immediate_lock():
    import sqlite3
    import threading

    jid = create_job(url="https://example.com/lock-read", auto_start=False)
    db_path = Config().db_path
    lock_acquired = threading.Event()
    lock_released = threading.Event()

    def hold_write_lock():
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE jobs SET expanded_count = expanded_count + 1 WHERE id = ?",
                (jid,),
            )
            lock_acquired.set()
            time.sleep(0.30)
            conn.commit()
        finally:
            conn.close()
            lock_released.set()

    t = threading.Thread(target=hold_write_lock)
    t.start()
    assert lock_acquired.wait(timeout=2.0)

    t0 = time.perf_counter()
    job = get_job(jid)
    all_jobs = list_jobs()
    elapsed = time.perf_counter() - t0
    still_locked = not lock_released.is_set()

    t.join(timeout=2.0)
    assert job is not None and job.id == jid
    assert any(j.id == jid for j in all_jobs)
    assert still_locked is True
    assert elapsed < 0.20


def test_new_db_legacy_user_version_0_reopen_and_future_version(tmp_path, monkeypatch):
    import sqlite3
    import database

    # 1. Fresh DB gets SCHEMA_VERSION and stays in delete journal_mode
    fresh_db = tmp_path / "fresh.db"
    cfg = Config()
    monkeypatch.setattr(cfg, "db_path", fresh_db)
    monkeypatch.setattr(cfg, "data_dir", tmp_path)
    Config._instance = cfg

    jid = create_job(url="https://example.com/fresh", auto_start=False)
    assert get_job(jid) is not None
    c = sqlite3.connect(str(fresh_db))
    assert c.execute("PRAGMA user_version").fetchone()[0] == database.SCHEMA_VERSION
    assert c.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    c.close()

    # 2. Legacy DB with user_version = 0 migrates without losing jobs or settings
    legacy_db = tmp_path / "legacy.db"
    c = sqlite3.connect(str(legacy_db))
    c.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("INSERT INTO settings (key, value) VALUES ('theme', 'Dark (Custom)')")
    c.execute(
        """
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
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            started_at TIMESTAMP,
            finished_at TIMESTAMP
        )
        """
    )
    c.execute(
        "INSERT INTO jobs (id, status, input_type, input_value) VALUES ('leg-1', 'done', 'url', 'https://example.com/leg')"
    )
    c.execute("PRAGMA user_version = 0")
    c.commit()
    c.close()

    monkeypatch.setattr(cfg, "db_path", legacy_db)
    migrated_job = get_job("leg-1")
    assert migrated_job is not None
    assert migrated_job.status == "done"
    assert database.get_setting("theme") == "Dark (Custom)"

    # Reopen and verify version + new columns + journal_mode
    c = sqlite3.connect(str(legacy_db))
    assert c.execute("PRAGMA user_version").fetchone()[0] == database.SCHEMA_VERSION
    assert c.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    cols = {r[1] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
    assert {"options_json", "worker_id", "heartbeat_at", "result_json"}.issubset(cols)
    c.close()
    assert get_job("leg-1").status == "done"

    # 3. Future DB with user_version > SCHEMA_VERSION is neither migrated nor downgraded
    future_ver = database.SCHEMA_VERSION + 5
    c = sqlite3.connect(str(legacy_db))
    c.execute(f"PRAGMA user_version = {future_ver}")
    c.commit()
    c.close()

    called = []
    monkeypatch.setattr(database, "_apply_schema_and_migrations", lambda _cur: called.append(True))
    assert database.ensure_database_ready() == future_ver
    assert called == []
    c = sqlite3.connect(str(legacy_db))
    assert c.execute("PRAGMA user_version").fetchone()[0] == future_ver
    c.close()


def test_restore_old_schema_backup_twice_same_path_migrates_both_times(tmp_path, monkeypatch):
    import sqlite3
    import database
    from utils.backup import restore_database

    active_db = tmp_path / "active.db"
    backup_db = tmp_path / "old_backup.db"

    # Build an old-schema backup (user_version = 0, missing options_json column)
    c = sqlite3.connect(str(backup_db))
    c.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("INSERT INTO settings (key, value) VALUES ('whisper_language', 'english')")
    c.execute(
        """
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
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            started_at TIMESTAMP,
            finished_at TIMESTAMP
        )
        """
    )
    c.execute(
        "INSERT INTO jobs (id, status, input_type, input_value) VALUES ('bak-1', 'done', 'url', 'https://example.com/bak')"
    )
    c.execute("PRAGMA user_version = 0")
    c.commit()
    c.close()

    cfg = Config()
    monkeypatch.setattr(cfg, "db_path", active_db)
    monkeypatch.setattr(cfg, "data_dir", tmp_path)
    Config._instance = cfg
    database.init_database()

    # Restore the old-schema backup twice in a row at the same path and process
    for _attempt in range(2):
        restore_database(str(backup_db))
        c = sqlite3.connect(str(active_db))
        assert c.execute("PRAGMA user_version").fetchone()[0] == 0
        c.close()

        job = get_job("bak-1")
        assert job is not None
        assert job.id == "bak-1"
        assert database.get_setting("whisper_language") == "english"

        c = sqlite3.connect(str(active_db))
        assert c.execute("PRAGMA user_version").fetchone()[0] == database.SCHEMA_VERSION
        assert c.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        cols = {r[1] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
        assert "options_json" in cols
        c.close()


def test_migration_failure_rolls_back_and_concurrent_first_access_succeeds(tmp_path, monkeypatch):
    import sqlite3
    import threading
    import database

    fail_db = tmp_path / "fail_then_ok.db"
    cfg = Config()
    monkeypatch.setattr(cfg, "db_path", fail_db)
    monkeypatch.setattr(cfg, "data_dir", tmp_path)
    Config._instance = cfg

    orig_apply = database._apply_schema_and_migrations

    def boom(cursor):
        cursor.execute("CREATE TABLE partial_table (id INTEGER PRIMARY KEY)")
        raise RuntimeError("simulated migration failure")

    monkeypatch.setattr(database, "_apply_schema_and_migrations", boom)
    with pytest.raises(RuntimeError, match="simulated migration failure"):
        database.ensure_database_ready()

    c = sqlite3.connect(str(fail_db))
    assert c.execute("PRAGMA user_version").fetchone()[0] == 0
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "partial_table" not in tables
    c.close()

    # Restore real migration and run concurrent first access from 4 threads
    monkeypatch.setattr(database, "_apply_schema_and_migrations", orig_apply)
    errors = []
    results = []

    def worker():
        try:
            results.append(database.ensure_database_ready())
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert errors == []
    assert results == [database.SCHEMA_VERSION] * 4


def test_schema_and_default_settings_require_version_bump(monkeypatch):
    import database

    expected_version = 6
    expected_fingerprint = "147e36191d753e187b8b9b6927aa908a2e5fcbf1d4948bcd48ae489c8ae0c40b"

    assert database.SCHEMA_VERSION == expected_version, (
        "SCHEMA_VERSION changed; update expected_version and expected_fingerprint in this guard test."
    )
    assert database.compute_schema_and_defaults_fingerprint() == expected_fingerprint, (
        "Database schema or DEFAULT_SETTINGS changed without incrementing database.SCHEMA_VERSION!"
    )

    # Prove the guard detects a DEFAULT_SETTINGS mutation when SCHEMA_VERSION is unchanged
    monkeypatch.setitem(database.DEFAULT_SETTINGS, "_guard_probe_key", "1")
    assert database.compute_schema_and_defaults_fingerprint() != expected_fingerprint


def test_schema_fingerprint_identical_across_different_homes(tmp_path):
    import os
    import subprocess
    import sys
    import database

    repo_root = str(Path(__file__).resolve().parents[1])
    home_a = tmp_path / "home_alpha"
    home_b = tmp_path / "home_beta"
    home_a.mkdir()
    home_b.mkdir()

    def _run_with_home(home_dir: Path) -> str:
        env = dict(os.environ)
        env["HOME"] = str(home_dir)
        env["PYTHONPATH"] = repo_root
        out = subprocess.check_output(
            [
                sys.executable,
                "-B",
                "-c",
                "import database; print(database.compute_schema_and_defaults_fingerprint())",
            ],
            cwd=repo_root,
            env=env,
            text=True,
        )
        return out.strip()

    fp_a = _run_with_home(home_a)
    fp_b = _run_with_home(home_b)
    fp_current = database.compute_schema_and_defaults_fingerprint()

    assert fp_a == fp_b == fp_current


def test_late_heartbeat_never_overwrites_terminal_or_cancelled():
    from database import (
        claim_next_queued_job,
        get_job_row,
        insert_job,
        touch_job_heartbeat,
        update_job_fields,
    )

    for terminal_status in ("done", "failed", "cancelled"):
        jid = f"late-hb-{terminal_status}"
        insert_job(jid, "url", f"https://example.com/{terminal_status}", status="queued")
        assert claim_next_queued_job(worker_id="worker-x") == jid
        update_job_fields(
            jid,
            status=terminal_status,
            progress_json='{"by_stage":{"final":{"percent":100}},"last":{"percent":100}}',
            log_tail="final log line\n",
            worker_id=None if terminal_status != "cancelled" else "worker-x",
        )
        ok = touch_job_heartbeat(
            jid,
            "worker-x",
            progress_json='{"by_stage":{"stale":{"percent":10}},"last":{"percent":10}}',
            log_tail="stale log\n",
        )
        assert ok is False
        row = get_job_row(jid)
        assert row[1] == terminal_status
        assert '"percent":100' in (row[5] or "")
        assert row[6] == "final log line\n"


def test_touch_job_heartbeat_persists_progress_and_log_in_single_update(monkeypatch):
    import database
    from database import claim_next_queued_job, get_job_row, insert_job, touch_job_heartbeat

    insert_job("hb-single", "url", "https://example.com/hb-single", status="queued")
    assert claim_next_queued_job(worker_id="worker-hb") == "hb-single"

    orig_connect = database._connect
    sql_verbs = []

    def traced():
        conn = orig_connect()
        conn.set_trace_callback(
            lambda s: sql_verbs.append(s.strip().split()[0].upper()) if s.strip() else None
        )
        return conn

    monkeypatch.setattr(database, "_connect", traced)
    ok = touch_job_heartbeat(
        "hb-single",
        "worker-hb",
        progress_json='{"by_stage":{"download":{"percent":42}},"last":{"percent":42}}',
        log_tail="hb line 1\n",
    )
    assert ok is True
    assert sql_verbs.count("UPDATE") == 1
    assert sql_verbs.count("COMMIT") == 1

    monkeypatch.setattr(database, "_connect", orig_connect)
    row = get_job_row("hb-single")
    assert '"percent":42' in (row[5] or "")
    assert row[6] == "hb line 1\n"


def test_log_reader_repeated_unicode_window_and_loss():
    from app.jobs import JobLogReader, LOG_TAIL_MAX_CHARS, append_log

    reader = JobLogReader()
    jid = create_job(url="https://example.com/log", auto_start=False)
    line = "😀ç漢"  # Four code points including the newline.
    window = (line + "\n") * (LOG_TAIL_MAX_CHARS // 4)
    append_log(jid, window)
    first = reader.read(get_job(jid))
    assert not first.lost and first.lines == (line,) * 3000

    # Identical tail, completely different contents by position.
    append_log(jid, window)
    second = reader.read(list_jobs()[0])
    assert second == first
    assert not reader.read(get_job(jid)).lines

    append_log(jid, "missing\n" + window)
    job = get_job(jid)
    assert job.log_tail == window
    delta = reader.read(job)
    assert delta.lost and delta.lines == first.lines
    assert reader.read(job) == jobs_mod.LogDelta(())
    append_log(jid, "x" * (LOG_TAIL_MAX_CHARS + 1) + "\nfinal")
    assert reader.read(get_job(jid)) == jobs_mod.LogDelta(("final",), lost=True)
    append_log(jid, line)
    assert reader.read(get_job(jid)) == jobs_mod.LogDelta((line,))


def test_log_reader_legacy_rows_and_job_switch():
    from app.jobs import JobLogReader, append_log
    from app.models import job_from_row
    from database import get_job_row, insert_job

    reader = JobLogReader()
    insert_job("old", "url", "fixture", log_tail="antiga\n")
    legacy = job_from_row(get_job_row("old")[:13])
    assert reader.read(legacy).lines == ("antiga",)
    assert reader.read(get_job("old")).lines == ()
    append_log("old", "nova")
    assert reader.read(get_job("old")).lines == ("nova",)
    insert_job("other", "url", "fixture", log_tail="nova\n")
    assert reader.read(get_job("other")).lines == ("nova",)
    assert "log_position" not in get_job("other").to_dict()


def test_log_reader_external_process_heartbeat_and_terminal(monkeypatch):
    """An independent interpreter sees only committed snapshots, without Tk."""
    import json
    import subprocess
    import sys
    import threading

    from app.jobs import JobLogReader, append_log

    script = """
import json, sys
from config import Config
from app.jobs import JobLogReader, get_job
Config().db_path = sys.argv[1]
reader = JobLogReader()
for jid in sys.stdin:
    job = get_job(jid.strip())
    delta = reader.read(job)
    assert 'tkinter' not in sys.modules
    print(json.dumps([job.status, delta.lines, delta.lost, job.log_position]), flush=True)
"""
    jid = create_job(url="https://example.com/external", auto_start=False)
    local = JobLogReader()
    flushed = threading.Condition()
    last_position = 0
    original = jobs_mod.touch_job_heartbeat
    line = "á😀" * 1000

    def heartbeat(*args, **kwargs):
        nonlocal last_position
        ok = original(*args, **kwargs)
        if ok:
            with flushed:
                last_position = kwargs["log_position"]
                flushed.notify_all()
        return ok

    monkeypatch.setattr(jobs_mod, "touch_job_heartbeat", heartbeat)
    monkeypatch.setattr(jobs_mod, "JOB_HEARTBEAT_SECONDS", 0.025)

    with subprocess.Popen(
        [sys.executable, "-B", "-u", "-c", script, str(Config().db_path)],
        cwd=Path(__file__).resolve().parents[1],
        text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as child:
        def remote():
            child.stdin.write(jid + "\n")
            child.stdin.flush()
            return json.loads(child.stdout.readline())

        def process(job):
            assert remote()[1] == ["Job started (url)"]
            assert local.read(get_job(jid)).lines == ("Job started (url)",)
            for _ in range(8):
                append_log(jid, line)
                current = get_job(jid)
                assert local.read(current).lines == (line,)
                assert len(current.log_tail) <= jobs_mod.LOG_TAIL_MAX_CHARS
                with flushed:
                    assert flushed.wait_for(lambda: last_position == current.log_position, timeout=5)
                assert remote() == ["running", [line], False, current.log_position]
                assert remote()[1] == []
            return {"status": "done"}

        set_process_function(process)
        jobs_mod._run_one_job(jid)
        job = get_job(jid)
        assert job.status == "done", job.error_message
        assert remote() == ["done", ["Job finished: done"], False, job.log_position]
        assert local.read(job).lines == ("Job finished: done",)
        child.stdin.close()
        assert child.wait(timeout=5) == 0
