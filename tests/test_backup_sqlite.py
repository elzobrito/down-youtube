"""Backup must use SQLite API + quick_check + hash, not a silent broken copy."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def live_db(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "youtube_transcriber.db"

    import config as config_mod

    config_mod.Config._instance = None
    cfg = config_mod.Config()
    cfg.portable_mode = True
    cfg.data_dir = data_dir
    cfg.db_path = db_path
    config_mod.Config._instance = cfg

    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO items (name) VALUES ('alpha')")
    conn.commit()
    # Keep a connection open to simulate app using the DB
    open_conn = sqlite3.connect(str(db_path))
    open_conn.execute("INSERT INTO items (name) VALUES ('beta')")
    open_conn.commit()

    yield db_path, open_conn, tmp_path / "backups"

    open_conn.close()
    config_mod.Config._instance = None


def test_backup_api_quick_check_and_hash(live_db):
    from utils.backup import backup_database, quick_check, sha256_file

    db_path, _open_conn, dest = live_db
    dest.mkdir()
    target = backup_database(dest, source_path=db_path, filename="test.bak.db")
    assert target.exists()
    assert quick_check(target) == "ok"

    meta_path = target.with_suffix(target.suffix + ".meta.json")
    assert meta_path.exists()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["quick_check"] == "ok"
    assert meta["sha256"] == sha256_file(target)
    assert meta["method"] == "sqlite3.Connection.backup"

    # Restored content includes rows written while "app" had the DB open
    conn = sqlite3.connect(str(target))
    names = [r[0] for r in conn.execute("SELECT name FROM items ORDER BY id")]
    conn.close()
    assert names == ["alpha", "beta"]


def test_restore_replaces_destination(live_db):
    from utils.backup import backup_database, restore_database

    db_path, open_conn, dest = live_db
    dest.mkdir()
    backup = backup_database(dest, source_path=db_path, filename="snap.db")
    open_conn.close()

    # corrupt live by replacing content differently then restore
    conn = sqlite3.connect(str(db_path))
    conn.execute("DELETE FROM items")
    conn.execute("INSERT INTO items (name) VALUES ('gone')")
    conn.commit()
    conn.close()

    restore_database(backup, destination_path=db_path)
    conn = sqlite3.connect(str(db_path))
    names = [r[0] for r in conn.execute("SELECT name FROM items ORDER BY id")]
    conn.close()
    assert names == ["alpha", "beta"]


def test_failed_backup_leaves_no_file_and_keeps_the_previous_one(live_db, monkeypatch):
    from utils import backup

    db_path, _open_conn, dest = live_db
    good = backup.backup_database(dest, source_path=db_path, filename="a.db")
    before = good.read_bytes()
    monkeypatch.setattr(backup, "quick_check", lambda path: "danificado")
    with pytest.raises(backup.BackupCheckError):
        backup.backup_database(dest, source_path=db_path, filename="a.db")
    assert good.read_bytes() == before
    assert sorted(p.name for p in dest.iterdir()) == ["a.db", "a.db.meta.json"]


@pytest.fixture
def app_db(tmp_path, monkeypatch):
    import config
    from database import init_database, set_setting

    monkeypatch.setenv(config.DATA_DIR_ENV_VAR, str(tmp_path / "iso"))
    config.Config._instance = None
    init_database()
    set_setting("ollama_model", "antigo")
    yield tmp_path, Path(config.Config().db_path)
    config.Config._instance = None


def _model(path):
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("SELECT value FROM settings WHERE key='ollama_model'").fetchone()[0]
    finally:
        conn.close()


def test_restore_keeps_a_usable_copy_of_the_current_database(app_db):
    from app.settings import restore_keeping_copy, save_settings
    from utils.backup import backup_database

    folder, live = app_db
    old = backup_database(folder / "fora")
    save_settings({"ollama_model": "atual"})
    copy = restore_keeping_copy(str(old))
    assert (_model(live), _model(copy)) == ("antigo", "atual")
    # A cópia volta no mesmo processo, sem herdar a marca de manutenção.
    restore_keeping_copy(str(copy))
    assert _model(live) == "atual"
    save_settings({"ollama_model": "gravável"})


def test_restore_refusals_change_nothing(app_db, monkeypatch):
    from app import jobs, settings
    from utils.backup import backup_database

    folder, live = app_db
    backups = folder / "iso" / "backups"
    other = folder / "outro.db"
    other.write_bytes(b"isto nao e um banco" * 100)
    for path in (other, folder / "nada.db"):
        with pytest.raises(ValueError, match="não é um backup"):
            settings.restore_keeping_copy(str(path))
    good = backup_database(folder / "fora")
    settings.save_settings({"ollama_model": "atual"})

    def full(*args, **options):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(settings, "backup_database", full)
        with pytest.raises(OSError):
            settings.restore_keeping_copy(str(good))
    jobs.create_job(url="https://exemplo.org/v", auto_start=False)
    with pytest.raises(settings.ActiveWorkError):
        settings.restore_keeping_copy(str(good))
    assert _model(live) == "atual" and not list(backups.glob("*.bak-*"))


def test_damaged_database_needs_consent_and_is_kept(app_db):
    from app import settings
    from utils.backup import backup_database

    folder, live = app_db
    good = backup_database(folder / "fora")
    # Dano só no meio do arquivo: o cabeçalho e a consulta de trabalhos ainda respondem.
    size = live.stat().st_size
    with live.open("r+b") as handle:
        handle.seek(size - 8192)
        handle.write(b"\xff" * 8192)
    damaged = live.read_bytes()
    with pytest.raises(settings.CorruptDatabaseError):
        settings.restore_keeping_copy(str(good))
    copy = settings.restore_keeping_copy(str(good), allow_corrupt_destination=True)
    assert _model(live) == "antigo" and copy.read_bytes()[-8192:] == damaged[-8192:]
