"""Tests for app/settings.py (contract §10.4–10.6: atomic save & online-backup restore)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from config import Config, DATA_DIR_ENV_VAR
from database import get_setting, init_database, set_setting


@pytest.fixture
def iso_cfg(tmp_path, monkeypatch):
    iso = tmp_path / "iso_cfg"
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)
    Config._instance = None
    init_database()
    yield tmp_path, iso
    Config._instance = None


def test_control_atomic_save_settings_rolls_back_on_mid_failure(iso_cfg, monkeypatch):
    """Contract §10.4: Saving settings runs in a single transaction; a mid-save failure
    leaves ZERO keys partially updated."""
    import database
    from app.settings import get_setting_value, save_settings

    save_settings({"theme": "Light", "whisper_model": "small"})
    assert get_setting_value("theme") == "Light"
    assert get_setting_value("whisper_model") == "small"

    # Inject a failure on the 2nd key inside set_settings_bulk by replacing _connect
    # with a connection wrapper whose cursor raises on the 2nd INSERT/REPLACE.
    orig_connect = database._connect

    class _FailOnSecondCursor:
        def __init__(self, real_cur):
            self._cur = real_cur
            self._writes = 0

        def execute(self, sql, *args, **kwargs):
            if "INSERT OR REPLACE INTO settings" in sql:
                self._writes += 1
                if self._writes == 2:
                    raise sqlite3.OperationalError("simulated mid-transaction failure")
            return self._cur.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    class _FailConn:
        def __init__(self, real_conn):
            self._conn = real_conn

        def cursor(self):
            return _FailOnSecondCursor(self._conn.cursor())

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(database, "_connect", lambda: _FailConn(orig_connect()))

    with pytest.raises(sqlite3.OperationalError, match="simulated mid-transaction failure"):
        save_settings({"theme": "Dark (Custom)", "whisper_model": "large-v3"})

    monkeypatch.setattr(database, "_connect", orig_connect)
    # Neither key was changed
    assert get_setting("theme") == "Light"
    assert get_setting("whisper_model") == "small"


def test_defect_restore_backup_visible_to_already_open_connection_without_wal(iso_cfg):
    """Contract §10.5–10.6: Restoring a backup via SQLite Backup API makes restored data
    immediately visible to an already-open SQLite connection, without enabling WAL."""
    from database import restore_database_guarded, set_settings_bulk
    from utils.backup import backup_database

    _tmp, iso = iso_cfg
    set_settings_bulk({"theme": "BackupTheme"})
    bkp_path = backup_database(iso / "backups")

    # Mutate live DB AFTER backup
    set_settings_bulk({"theme": "LiveModifiedTheme"})
    assert get_setting("theme") == "LiveModifiedTheme"

    # Open a connection BEFORE restore and read live value
    open_conn = sqlite3.connect(str(Config().db_path))
    try:
        before_val = open_conn.execute("SELECT value FROM settings WHERE key = 'theme'").fetchone()[0]
        assert before_val == "LiveModifiedTheme"

        # Restore via restore_database_guarded (SQLite Online Backup API)
        restore_database_guarded(str(bkp_path))

        # The ALREADY-OPEN connection must immediately see the restored value!
        after_val = open_conn.execute("SELECT value FROM settings WHERE key = 'theme'").fetchone()[0]
        assert after_val == "BackupTheme", (
            f"Already-open connection did not see restored data (got {after_val!r})"
        )
        jm = open_conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(jm).lower() != "wal"

        # Also verify the app.settings.restore_backup wrapper
        from app.settings import restore_backup, save_settings

        save_settings({"theme": "SecondMutation"})
        restore_backup(str(bkp_path))
        assert open_conn.execute("SELECT value FROM settings WHERE key = 'theme'").fetchone()[0] == "BackupTheme"
    finally:
        open_conn.close()


def test_defect_restore_external_writer_during_copy_never_silently_loses_job(iso_cfg, monkeypatch):
    """External writer during restore copy must either receive an error or wait and
    persist AFTER restore; an accepted job must NEVER silently vanish."""
    import threading
    import database
    from utils.backup import backup_database

    _tmp, iso = iso_cfg
    db_path = Path(Config().db_path)
    database.set_settings_bulk({"theme": "BackupTheme"})
    bkp_path = backup_database(iso / "backups")
    database.set_settings_bulk({"theme": "LiveTheme"})

    orig_connect = sqlite3.connect
    after_hook = {"ready": False}
    writer_result = {"ok": False, "err": None}

    def _mark_after_hook(_tmp_path, _dst_path):
        after_hook["ready"] = True

    def _hooked_connect(path, *args, **kwargs):
        conn = orig_connect(path, *args, **kwargs)
        if after_hook["ready"] and ".restore-tmp-" in str(path):
            def _writer():
                try:
                    c = orig_connect(str(db_path), timeout=0.3)
                    c.execute(
                        "INSERT INTO jobs (id, input_type, input_value, status) "
                        "VALUES ('ext-writer-job-1', 'url', 'https://example.com/w', 'queued')"
                    )
                    c.commit()
                    c.close()
                    writer_result["ok"] = True
                except Exception as exc:
                    writer_result["err"] = repr(exc)

            t = threading.Thread(target=_writer)
            t.start()
            t.join(timeout=1.5)
        return conn

    monkeypatch.setattr(sqlite3, "connect", _hooked_connect)
    database.restore_database_guarded(
        str(bkp_path),
        before_replace_hook=_mark_after_hook,
        lock_timeout_seconds=0.5,
    )

    check = orig_connect(str(db_path))
    try:
        row = check.execute("SELECT id FROM jobs WHERE id = 'ext-writer-job-1'").fetchone()
    finally:
        check.close()

    if writer_result["ok"]:
        assert row is not None, "External writer succeeded during restore copy, then job silently vanished!"
    else:
        assert writer_result["err"] is not None


def test_defect_restore_active_reader_raises_active_work_error_within_timeout(iso_cfg, monkeypatch):
    """With an active reader holding a shared lock, restore_database_guarded must fail
    with ActiveWorkError within lock_timeout_seconds and leave the live DB intact;
    and a reader arriving during the copy window must never hang backup()."""
    import threading
    import time
    import database
    from utils.backup import backup_database

    _tmp, iso = iso_cfg
    db_path = Path(Config().db_path)
    database.set_settings_bulk({"theme": "BackupTheme"})
    bkp_path = backup_database(iso / "backups")
    database.set_settings_bulk({"theme": "LiveTheme"})

    # Part 1: Reader attempting to acquire shared lock right when staged_conn opens.
    # In the buggy code (ROLLBACK before backup), the reader grabs SHARED lock and backup() hangs forever.
    orig_connect = sqlite3.connect
    after_hook_b = {"ready": False}
    held_reader = {"conn": None}

    def _mark_after_hook_b(_tmp_path, _dst_path):
        after_hook_b["ready"] = True

    def _hooked_connect(path, *args, **kwargs):
        conn = orig_connect(path, *args, **kwargs)
        if after_hook_b["ready"] and ".restore-tmp-" in str(path):
            rc = orig_connect(str(db_path), timeout=0.2, check_same_thread=False)
            rc.isolation_level = None
            try:
                rc.execute("BEGIN DEFERRED")
                rc.execute("SELECT value FROM settings LIMIT 1").fetchall()
                held_reader["conn"] = rc
            except sqlite3.OperationalError:
                rc.close()
        return conn

    monkeypatch.setattr(sqlite3, "connect", _hooked_connect)
    outcome = {"done": False, "err": None}

    def _run_restore():
        try:
            database.restore_database_guarded(
                str(bkp_path),
                before_replace_hook=_mark_after_hook_b,
                lock_timeout_seconds=0.4,
            )
        except Exception as exc:
            outcome["err"] = exc
        finally:
            outcome["done"] = True

    th = threading.Thread(target=_run_restore, daemon=True)
    t1 = time.monotonic()
    th.start()
    th.join(timeout=2.0)
    elapsed_b = time.monotonic() - t1
    finished_while_reader_held = outcome["done"]

    # Always clean up held reader so thread can exit if it was stuck
    if held_reader["conn"] is not None:
        try:
            if held_reader["conn"].in_transaction:
                held_reader["conn"].execute("ROLLBACK")
            held_reader["conn"].close()
        except Exception:
            pass
        th.join(timeout=2.0)

    monkeypatch.setattr(sqlite3, "connect", orig_connect)

    assert finished_while_reader_held, (
        f"restore_database_guarded hung for >{elapsed_b:.2f}s with active reader during copy window!"
    )
    assert outcome["err"] is None or isinstance(outcome["err"], database.ActiveWorkError)

    # Part 2: Active reader opened right before step 4 (after pre-check) -> ActiveWorkError within timeout
    database.set_settings_bulk({"theme": "LiveTheme"})
    reader_a = orig_connect(str(db_path))
    reader_a.isolation_level = None
    try:
        def _open_reader_before_lock(_tmp_path, _dst_path):
            reader_a.execute("BEGIN DEFERRED")
            reader_a.execute("SELECT value FROM settings LIMIT 1").fetchall()

        t0 = time.monotonic()
        with pytest.raises(database.ActiveWorkError):
            database.restore_database_guarded(
                str(bkp_path),
                before_replace_hook=_open_reader_before_lock,
                lock_timeout_seconds=0.4,
            )
        elapsed_a = time.monotonic() - t0
        assert elapsed_a < 3.0, f"Active reader took too long: {elapsed_a:.2f}s"
    finally:
        if reader_a.in_transaction:
            reader_a.execute("ROLLBACK")
        reader_a.close()
    assert get_setting("theme") == "LiveTheme"
    check = orig_connect(str(db_path))
    try:
        assert check.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        check.close()
