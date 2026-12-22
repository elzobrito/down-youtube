"""Integrity tests for Settings single-transaction save and guarded DB restore (GUI-PERF-007)."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tkinter as tk
from pathlib import Path

import pytest

import database
from app import jobs as jobs_mod
from config import Config
from database import (
    ActiveWorkError,
    SCHEMA_VERSION,
    get_setting,
    init_database,
    restore_database_guarded,
    set_setting,
)
from utils.backup import backup_database


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Fully isolated temporary DB and HOME for every test (never touches real DB)."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    db = tmp_path / "settings-restore.db"
    cfg = Config()
    monkeypatch.setattr(cfg, "db_path", db)
    monkeypatch.setattr(cfg, "data_dir", tmp_path)
    Config._instance = cfg
    init_database()

    monkeypatch.setattr("gui.app.start_worker_loop", lambda: None)
    monkeypatch.setattr(jobs_mod, "start_worker_loop", lambda: None)
    jobs_mod.stop_worker_loop(timeout=1.0)
    yield tmp_path, db
    jobs_mod.stop_worker_loop(timeout=1.0)


@pytest.fixture
def tk_app(isolated_env):
    _tmp_path, _db = isolated_env
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    from gui.app import YouTubeTranscriberApp

    app = YouTubeTranscriberApp(root)
    yield app
    app._begin_shutdown()
    try:
        root.destroy()
    except tk.TclError:
        pass


def test_save_settings_single_transaction_and_rollback_on_mid_failure(tk_app, isolated_env, monkeypatch):
    _tmp_path, db = isolated_env
    infos = []
    errors = []
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showinfo", lambda t, m: infos.append((t, m)))
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showerror", lambda t, m: errors.append((t, m)))

    tab = tk_app.settings_tab
    tab.ffmpeg_var.set("/opt/custom/ffmpeg-v1")
    tab.language_var.set("english")
    tab.theme_var.set("Dark (Custom)")

    # 1. Trace SQL: all settings must commit in exactly 1 transaction
    orig_connect = database._connect
    sql_verbs = []

    def traced():
        conn = orig_connect()
        conn.set_trace_callback(
            lambda s: sql_verbs.append(s.strip().split()[0].upper()) if s.strip() else None
        )
        return conn

    monkeypatch.setattr(database, "_connect", traced)
    tab._save_settings()
    monkeypatch.setattr(database, "_connect", orig_connect)

    assert errors == []
    assert len(infos) == 1
    assert sql_verbs.count("BEGIN") == 1
    assert sql_verbs.count("COMMIT") == 1
    assert get_setting("ffmpeg_path") == "/opt/custom/ffmpeg-v1"
    assert get_setting("whisper_language") == "english"
    assert get_setting("theme") == "Dark (Custom)"

    # 2. Simulate failure mid-way through saving via SQLite trigger on 'theme'
    conn = sqlite3.connect(str(db))
    conn.execute(
        """
        CREATE TRIGGER fail_on_theme
        BEFORE INSERT ON settings
        WHEN NEW.key = 'theme'
        BEGIN
            SELECT RAISE(ABORT, 'simulated mid-save failure');
        END;
        """
    )
    conn.commit()
    conn.close()

    tab.ffmpeg_var.set("/opt/broken/ffmpeg-v2")
    tab.language_var.set("spanish")
    tab.theme_var.set("Light (Custom)")
    tab._save_settings()

    # Error is shown and ALL previous preferences remain intact (no partial write)
    assert len(errors) == 1
    assert "simulated mid-save failure" in errors[0][1]
    assert get_setting("ffmpeg_path") == "/opt/custom/ffmpeg-v1"
    assert get_setting("whisper_language") == "english"
    assert get_setting("theme") == "Dark (Custom)"


def test_restore_refused_for_queued_running_and_external_process_jobs(tk_app, isolated_env, monkeypatch):
    tmp_path, db = isolated_env
    set_setting("whisper_language", "french")
    backup_file = backup_database(tmp_path / "baks", source_path=db, filename="clean.db")
    set_setting("whisper_language", "portuguese")

    warnings = []
    infos = []
    errors = []
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showwarning", lambda t, m: warnings.append((t, m)))
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showinfo", lambda t, m: infos.append((t, m)))
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showerror", lambda t, m: errors.append((t, m)))
    monkeypatch.setattr("gui.tabs.settings_tab.filedialog.askopenfilename", lambda **_kw: str(backup_file))

    # 1. Queued job (not yet started) blocks restore with visible warning
    j_queued = jobs_mod.create_job(url="https://example.com/queued1", auto_start=False)
    with pytest.raises(ActiveWorkError):
        restore_database_guarded(backup_file)
    tk_app.settings_tab._restore_database()
    assert len(warnings) == 1
    assert get_setting("whisper_language") == "portuguese"

    # 2. Running job in the same process blocks restore
    database.update_job_fields(j_queued, status="running")
    with pytest.raises(ActiveWorkError):
        restore_database_guarded(backup_file)
    tk_app.settings_tab._restore_database()
    assert len(warnings) == 2
    assert get_setting("whisper_language") == "portuguese"
    database.update_job_fields(j_queued, status="done")

    # 3. Job created by ANOTHER process blocks restore
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            (
                "import sqlite3, sys; "
                "c = sqlite3.connect(sys.argv[1]); "
                "c.execute(\"INSERT INTO jobs (id, status, input_type, input_value) VALUES ('ext-proc-1', 'running', 'url', 'https://example.com/ext')\"); "
                "c.commit(); c.close()"
            ),
            str(db),
        ],
        check=True,
    )
    with pytest.raises(ActiveWorkError):
        restore_database_guarded(backup_file)
    tk_app.settings_tab._restore_database()
    assert len(warnings) == 3
    assert infos == []
    assert errors == []
    assert get_setting("whisper_language") == "portuguese"


def test_restore_refused_when_other_process_creates_job_between_check_and_replace(isolated_env):
    tmp_path, db = isolated_env
    set_setting("whisper_language", "german")
    backup_file = backup_database(tmp_path / "baks", source_path=db, filename="race.db")
    set_setting("whisper_language", "portuguese")

    def spawn_external_job(_tmp_file, live_db):
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                (
                    "import sqlite3, sys; "
                    "c = sqlite3.connect(sys.argv[1]); "
                    "c.execute(\"INSERT INTO jobs (id, status, input_type, input_value) VALUES ('race-job-1', 'queued', 'url', 'https://example.com/race')\"); "
                    "c.commit(); c.close()"
                ),
                str(live_db),
            ],
            check=True,
        )

    with pytest.raises(ActiveWorkError):
        restore_database_guarded(backup_file, before_replace_hook=spawn_external_job)

    # Current DB and the newly created external job must remain intact, no temp files left
    assert get_setting("whisper_language") == "portuguese"
    job = jobs_mod.get_job("race-job-1")
    assert job is not None and job.status == "queued"
    assert list(db.parent.glob("*.restore-tmp-*")) == []


def test_restore_failure_midway_preserves_current_db(isolated_env, monkeypatch):
    tmp_path, db = isolated_env
    set_setting("whisper_language", "italian")
    backup_file = backup_database(tmp_path / "baks", source_path=db, filename="failmid.db")
    set_setting("whisper_language", "portuguese")
    j_done = jobs_mod.create_job(url="https://example.com/keepme", auto_start=False)
    database.update_job_fields(j_done, status="done")

    copied_state = {"pages_copied": 0}

    def fail_midway_backup(src_conn, dst_conn):
        def _progress(_status, remaining, total):
            copied_state["pages_copied"] = total - remaining
            if copied_state["pages_copied"] >= 1 and remaining > 0:
                raise OSError("simulated disk error during backup")

        src_conn.backup(dst_conn, pages=1, progress=_progress)

    monkeypatch.setattr(database, "_backup_sqlite_database", fail_midway_backup)
    with pytest.raises(OSError, match="simulated disk error"):
        restore_database_guarded(backup_file)

    assert copied_state["pages_copied"] >= 1
    # Current DB preserved intact, passes quick_check, and temp file cleaned up
    check_conn = sqlite3.connect(str(db))
    try:
        assert check_conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        check_conn.close()
    assert get_setting("whisper_language") == "portuguese"
    assert jobs_mod.get_job(j_done) is not None
    assert list(db.parent.glob("*.restore-tmp-*")) == []


def test_restore_succeeds_when_idle_and_migrates_old_schema_backup(tk_app, isolated_env, monkeypatch):
    tmp_path, db = isolated_env
    old_backup = tmp_path / "legacy_v0_backup.db"

    # Create an old-schema backup (user_version=0, required app tables + jobs without options_json)
    c = sqlite3.connect(str(old_backup))
    c.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("INSERT INTO settings (key, value) VALUES ('whisper_language', 'spanish')")
    c.execute(
        "CREATE TABLE videos (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL, video_id TEXT, title TEXT)"
    )
    c.execute(
        """
        CREATE TABLE transcriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            full_text TEXT
        )
        """
    )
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
        "INSERT INTO jobs (id, status, input_type, input_value) VALUES ('old-done-1', 'done', 'url', 'https://example.com/old')"
    )
    c.execute("PRAGMA user_version = 0")
    c.commit()
    c.close()

    infos = []
    warnings = []
    errors = []
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showinfo", lambda t, m: infos.append((t, m)))
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showwarning", lambda t, m: warnings.append((t, m)))
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showerror", lambda t, m: errors.append((t, m)))
    monkeypatch.setattr("gui.tabs.settings_tab.filedialog.askopenfilename", lambda **_kw: str(old_backup))

    tk_app.settings_tab._restore_database()

    assert warnings == []
    assert errors == []
    assert len(infos) == 1
    assert get_setting("whisper_language") == "spanish"
    restored_job = jobs_mod.get_job("old-done-1")
    assert restored_job is not None and restored_job.status == "done"

    c = sqlite3.connect(str(db))
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    cols = {r[1] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
    assert "options_json" in cols
    c.close()


def test_restore_backup_migration_failure_leaves_current_db_intact(isolated_env, monkeypatch):
    tmp_path, db = isolated_env
    set_setting("whisper_language", "portuguese")

    # Old-schema backup (user_version=0) that passes quick_check and table check,
    # but fails during migration before replace.
    bad_mig_backup = tmp_path / "bad_mig_backup.db"
    c = sqlite3.connect(str(bad_mig_backup))
    c.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("INSERT INTO settings (key, value) VALUES ('whisper_language', 'french')")
    c.execute(
        "CREATE TABLE videos (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL, video_id TEXT, title TEXT)"
    )
    c.execute("CREATE TABLE transcriptions (id INTEGER PRIMARY KEY AUTOINCREMENT, video_id INTEGER NOT NULL)")
    c.execute("PRAGMA user_version = 0")
    c.commit()
    c.close()

    def boom_migration(_cursor):
        raise RuntimeError("simulated migration boom")

    monkeypatch.setattr(database, "_apply_schema_and_migrations", boom_migration)

    with pytest.raises(RuntimeError, match="simulated migration boom"):
        restore_database_guarded(bad_mig_backup)

    # Current DB must be completely untouched and no temp files left behind
    assert get_setting("whisper_language") == "portuguese"
    assert list(db.parent.glob("*.restore-tmp-*")) == []


def test_restore_rejects_foreign_sqlite_empty_file_and_newer_schema_version(isolated_env):
    tmp_path, db = isolated_env
    set_setting("whisper_language", "portuguese")

    # 1. SQLite from another program
    foreign_db = tmp_path / "other_app.db"
    c = sqlite3.connect(str(foreign_db))
    c.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    c.execute("INSERT INTO notes (body) VALUES ('hello')")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="tabelas obrigatórias"):
        restore_database_guarded(foreign_db)
    assert get_setting("whisper_language") == "portuguese"

    # 2. Empty file (0 bytes)
    empty_file = tmp_path / "empty.db"
    empty_file.write_bytes(b"")
    with pytest.raises(ValueError, match="vazio"):
        restore_database_guarded(empty_file)
    assert get_setting("whisper_language") == "portuguese"

    # 3. Backup with newer schema version (user_version > SCHEMA_VERSION)
    newer_backup = backup_database(tmp_path / "baks", source_path=db, filename="newer.db")
    c = sqlite3.connect(str(newer_backup))
    c.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 3}")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="mais nova"):
        restore_database_guarded(newer_backup)
    assert get_setting("whisper_language") == "portuguese"


def test_restore_corrupt_current_db_without_and_with_confirmation(tk_app, isolated_env, monkeypatch):
    tmp_path, db = isolated_env
    set_setting("whisper_language", "german")
    good_backup = backup_database(tmp_path / "baks", source_path=db, filename="good.db")

    # Corrupt the live DB header
    corrupt_bytes = b"CORRUPTED_HEADER_NOT_SQLITE_" + (b"\x00" * 128)
    db.write_bytes(corrupt_bytes)

    infos = []
    warnings = []
    errors = []
    asks = []
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showinfo", lambda t, m: infos.append((t, m)))
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showwarning", lambda t, m: warnings.append((t, m)))
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showerror", lambda t, m: errors.append((t, m)))
    monkeypatch.setattr("gui.tabs.settings_tab.filedialog.askopenfilename", lambda **_kw: str(good_backup))

    # 1. Without explicit confirmation -> damaged file stays in place, not restored
    monkeypatch.setattr(
        "gui.tabs.settings_tab.messagebox.askyesno",
        lambda t, m: (asks.append((t, m)), False)[1],
    )
    tk_app.settings_tab._restore_database()
    assert len(asks) == 1
    assert "danificado" in asks[0][1].lower()
    assert errors == []
    assert infos == []
    assert db.read_bytes() == corrupt_bytes
    assert list(db.parent.glob("*.corrupt-*")) == []

    # 2. With explicit confirmation -> damaged file preserved under .corrupt-* and backup restored
    monkeypatch.setattr(
        "gui.tabs.settings_tab.messagebox.askyesno",
        lambda t, m: (asks.append((t, m)), True)[1],
    )
    tk_app.settings_tab._restore_database()
    assert len(asks) == 2
    assert errors == []
    assert len(infos) == 1
    corrupt_copies = list(db.parent.glob("*.corrupt-*"))
    assert len(corrupt_copies) == 1
    assert corrupt_copies[0].read_bytes() == corrupt_bytes
    assert get_setting("whisper_language") == "german"


def test_restore_refuses_busy_or_locked_current_db(tk_app, isolated_env, monkeypatch):
    import threading

    tmp_path, db = isolated_env
    set_setting("whisper_language", "italian")
    backup_file = backup_database(tmp_path / "baks", source_path=db, filename="locked_test.db")
    set_setting("whisper_language", "portuguese")

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_exclusive_lock():
        conn = sqlite3.connect(str(db))
        conn.isolation_level = None
        try:
            conn.execute("BEGIN EXCLUSIVE")
            lock_acquired.set()
            release_lock.wait(timeout=5.0)
            conn.execute("ROLLBACK")
        finally:
            conn.close()

    t = threading.Thread(target=hold_exclusive_lock, daemon=True)
    t.start()
    assert lock_acquired.wait(timeout=2.0)

    try:
        # Must raise ActiveWorkError (never CorruptDatabaseError) when DB is merely locked/busy
        with pytest.raises(ActiveWorkError, match="ocupado"):
            restore_database_guarded(backup_file, lock_timeout_seconds=0.1)

        # In GUI, _is_busy raising locked OperationalError shows warning and never asks to overwrite
        warnings = []
        asks = []
        monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showwarning", lambda t, m: warnings.append((t, m)))
        monkeypatch.setattr("gui.tabs.settings_tab.messagebox.askyesno", lambda t, m: (asks.append((t, m)), True)[1])
        monkeypatch.setattr(
            tk_app,
            "_is_busy",
            lambda: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
        )
        tk_app.settings_tab._restore_database()
        assert len(warnings) == 1
        assert asks == []
    finally:
        release_lock.set()
        t.join(timeout=2.0)

    assert get_setting("whisper_language") == "portuguese"
