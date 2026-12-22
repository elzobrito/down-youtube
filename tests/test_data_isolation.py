"""QT-02A tests: data directory isolation, legacy guard, portable v2 paths, and min_writer_schema."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import config as config_mod
import database
from config import Config
from database import init_database, set_setting

DATA_DIR_ENV_VAR = "YT_TRANSCRIBER_DATA_DIR"


REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def reset_config_singleton(monkeypatch):
    old_tmpdir = os.environ.get("TMPDIR")
    old_tempdir = tempfile.tempdir
    old_xdg = os.environ.get("XDG_CACHE_HOME")
    Config._instance = None
    yield
    Config._instance = None
    if old_tmpdir is None:
        os.environ.pop("TMPDIR", None)
    else:
        os.environ["TMPDIR"] = old_tmpdir
    tempfile.tempdir = old_tempdir
    if old_xdg is None:
        os.environ.pop("XDG_CACHE_HOME", None)
    else:
        os.environ["XDG_CACHE_HOME"] = old_xdg


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int]]:
    out = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if p.is_file():
            h = hashlib.sha256(p.read_bytes()).hexdigest()
            out[rel] = (h, p.stat().st_mtime_ns)
        elif p.is_dir():
            out[rel + "/"] = ("DIR", 0)
    return out


# ===========================================================================
# SECTION A — Defect reproduction tests (fail on pre-QT-02A code)
# ===========================================================================


def test_defect_isolated_env_overrides_portable_and_redirects_tmp_cache(tmp_path, monkeypatch):
    """YT_TRANSCRIBER_DATA_DIR must override portable.flag, set portable_mode=False,
    and redirect TMPDIR, tempfile.tempdir, and XDG_CACHE_HOME inside the isolated root."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "portable.flag").write_text("1", encoding="utf-8")
    iso_dir = tmp_path / "isolated_data"

    monkeypatch.chdir(app_dir)
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso_dir))
    Config._instance = None

    cfg = Config()
    assert cfg.portable_mode is False, "YT_TRANSCRIBER_DATA_DIR must override portable.flag"
    assert Path(cfg.data_dir).resolve() == iso_dir.resolve()
    assert Path(os.environ["TMPDIR"]).resolve().is_relative_to(iso_dir.resolve())
    assert Path(tempfile.tempdir).resolve().is_relative_to(iso_dir.resolve())
    assert Path(os.environ["XDG_CACHE_HOME"]).resolve().is_relative_to(iso_dir.resolve())


def test_defect_legacy_data_without_v2_blocks_entrypoints_without_touching_files(tmp_path):
    """Without YT_TRANSCRIBER_DATA_DIR and without v2/, existing legacy data must block
    CLI, main.py, API, and GUI cleanly (no traceback, non-zero exit) without creating v2/
    or altering any legacy file. CLI --help must still succeed."""
    fake_home = tmp_path / "home"
    legacy_dir = fake_home / ".youtube_transcriber"
    legacy_dir.mkdir(parents=True)
    legacy_db = legacy_dir / "youtube_transcriber.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute("CREATE TABLE legacy_probe (x INT)")
    conn.execute("INSERT INTO legacy_probe VALUES (42)")
    conn.commit()
    conn.close()

    before = _snapshot_tree(legacy_dir)
    env = os.environ.copy()
    env["HOME"] = str(fake_home)
    env.pop(DATA_DIR_ENV_VAR, None)

    # 1. CLI --help must still work
    r_help = subprocess.run(
        [sys.executable, "-m", "cli.main", "--help"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_help.returncode == 0, f"CLI --help failed: {r_help.stderr}"

    # 2. CLI command must fail with readable message and no traceback
    r_cli = subprocess.run(
        [sys.executable, "-m", "cli.main", "jobs", "list"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_cli.returncode != 0, "CLI should refuse to run against legacy data without v2"
    assert "Traceback" not in r_cli.stderr
    assert DATA_DIR_ENV_VAR in (r_cli.stderr + r_cli.stdout)

    # 3. main.py with URL must fail with readable message and no traceback
    r_main = subprocess.run(
        [sys.executable, "main.py", "https://example.com/v1"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_main.returncode != 0, "main.py should refuse to run against legacy data without v2"
    assert "Traceback" not in r_main.stderr
    assert DATA_DIR_ENV_VAR in (r_main.stderr + r_main.stdout)

    # 4. API startup must fail cleanly with DataMigrationRequiredError
    r_api = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "from fastapi.testclient import TestClient\n"
            "from api.main import create_app\n"
            "app = create_app()\n"
            "try:\n"
            "    with TestClient(app) as c:\n"
            "        c.get('/v1/jobs')\n"
            "except Exception as e:\n"
            "    print(type(e).__name__, str(e))\n"
            "    sys.exit(3)\n"
            "sys.exit(0)\n",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_api.returncode == 3, f"API did not block legacy data: rc={r_api.returncode} out={r_api.stdout} err={r_api.stderr}"
    assert "DataMigrationRequiredError" in r_api.stdout

    # 5. GUI entrypoint must refuse cleanly without touching legacy files
    gui_env = env.copy()
    gui_env.pop("DISPLAY", None)
    r_gui = subprocess.run(
        [sys.executable, "-c", "from gui.app import run; run()"],
        cwd=str(REPO_ROOT),
        env=gui_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_gui.returncode != 0, "GUI should refuse legacy data without v2"
    assert "Traceback" not in r_gui.stderr
    assert DATA_DIR_ENV_VAR in (r_gui.stderr + r_gui.stdout)

    # 5. Legacy directory is 100% untouched (no v2/ created, same hashes & mtimes)
    assert not (legacy_dir / "v2").exists()
    assert _snapshot_tree(legacy_dir) == before


def test_defect_portable_v2_relative_media_paths_start_from_app_dir(tmp_path, monkeypatch):
    """In portable mode, data_dir is <app>/data/v2, and relative media storage paths
    must still resolve relative to <app> (not <app>/data)."""
    app_dir = tmp_path / "portable_app"
    app_dir.mkdir()
    (app_dir / "portable.flag").write_text("1", encoding="utf-8")
    media = app_dir / "media" / "clip.wav"
    media.parent.mkdir()
    media.write_bytes(b"RIFF")

    monkeypatch.delenv(DATA_DIR_ENV_VAR, raising=False)
    monkeypatch.chdir(app_dir)
    Config._instance = None

    cfg = Config()
    assert cfg.portable_mode is True
    assert Path(cfg.data_dir).resolve() == (app_dir / "data" / "v2").resolve()

    rel = database.to_storage_path(str(media))
    assert rel == str(Path("media") / "clip.wav"), f"Unexpected relative storage path: {rel}"
    assert Path(database.from_storage_path(rel)).resolve() == media.resolve()


def test_defect_isolated_mode_blocks_external_output_symlink_rag_and_stages_cookies(
    tmp_path, monkeypatch
):
    """In isolated mode:
    - external output_dir is replaced with <iso>/output with a warning
    - symlink pointing outside iso is refused for write/cleanup/restore
    - absolute / '..' rag_db_name is refused
    - external cookies_path and cwd cookies.txt are copied inside iso with 0600 permissions."""
    iso_dir = tmp_path / "iso"
    ext_dir = tmp_path / "external_prod"
    ext_dir.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso_dir))
    Config._instance = None
    init_database()

    # 1. External output_dir replaced with warning
    from core.worker import TranscriberWorker

    set_setting("output_dir", str(ext_dir / "exports"))
    logs = []
    worker = TranscriberWorker(logs.append, lambda _: None, lambda: None)
    cfg_dict = worker._get_current_config()
    resolved_out = Path(cfg_dict["output_dir"]).resolve()
    assert resolved_out.is_relative_to(iso_dir.resolve()), (
        f"External output_dir was NOT redirected inside isolated root: {resolved_out}"
    )
    assert any("isolado" in m.lower() for m in logs)

    # 2. Symlink escaping isolated root is rejected on _cleanup
    ext_victim = ext_dir / "victim.wav"
    ext_victim.write_bytes(b"DO_NOT_DELETE")
    escape_link = iso_dir / "link_out.wav"
    escape_link.symlink_to(ext_victim)
    worker._cleanup(str(escape_link), keep_audio=False)
    assert ext_victim.exists() and ext_victim.read_bytes() == b"DO_NOT_DELETE"

    # 3. Absolute or '..' rag_db_name is refused
    from core import rag_bridge

    set_setting("rag_db_name", str(ext_dir / "outside.sqlite"))
    with pytest.raises(PermissionError):
        rag_bridge.rag_db_path()
    set_setting("rag_db_name", "../external_prod/outside.sqlite")
    with pytest.raises(PermissionError):
        rag_bridge.rag_db_path()
    set_setting("rag_db_name", "youtube_rag.sqlite")
    assert rag_bridge.rag_db_path().resolve().is_relative_to(iso_dir.resolve())

    # 4. External cookies_path staged inside iso with 0600 (source untouched, path not logged)
    ext_cookies = ext_dir / "secret_cookies.txt"
    ext_cookies.write_text("# Netscape HTTP Cookie File\nsecret_token_xyz\n", encoding="utf-8")
    set_setting("cookies_path", str(ext_cookies))
    logs.clear()
    cfg_c = worker._get_current_config()
    staged = Path(cfg_c["cookies_path"])
    assert staged.resolve().is_relative_to(iso_dir.resolve())
    assert staged.resolve() != ext_cookies.resolve()
    assert stat.S_IMODE(staged.stat().st_mode) == 0o600
    assert "secret_token_xyz" in staged.read_text(encoding="utf-8")
    assert all("secret_cookies.txt" not in m and "secret_token_xyz" not in m for m in logs)


# ===========================================================================
# SECTION B — Control tests (pass both before and after QT-02A)
# ===========================================================================


def test_control_isolated_allows_external_read_and_manual_backup(tmp_path, monkeypatch):
    """Control: reading external files and manual backup_database to a user-chosen external
    directory remain allowed in isolated mode."""
    from utils.backup import backup_database

    iso_dir = tmp_path / "iso"
    ext_bkp = tmp_path / "user_chosen_backup_dir"
    ext_media = tmp_path / "external_media.wav"
    ext_media.write_bytes(b"RIFF_TEST")

    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso_dir))
    Config._instance = None
    init_database()

    assert ext_media.read_bytes() == b"RIFF_TEST"
    bkp = backup_database(str(ext_bkp))
    assert bkp.exists() and bkp.parent.resolve() == ext_bkp.resolve()


# ===========================================================================
# SECTION C — New API tests (min_writer_schema read-only guard & forward compat)
# ===========================================================================


def test_new_min_writer_schema_blocks_all_writes_and_allows_reads(tmp_path, monkeypatch):
    """When app_meta.min_writer_schema > SCHEMA_VERSION, DB opens in mode=ro:
    reads succeed, and every write operation raises SchemaReadOnlyError."""
    from app.jobs import cancel_job, create_job, get_job, list_jobs, reconcile_jobs_on_startup
    from core import rag_bridge
    from database import (
        SCHEMA_VERSION,
        SchemaReadOnlyError,
        add_video,
        claim_next_queued_job,
        insert_job,
        restore_database_guarded,
        set_settings_bulk,
    )
    from utils.backup import backup_database

    iso_dir = tmp_path / "iso_ro"
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso_dir))
    Config._instance = None
    init_database()

    jid = create_job(url="https://example.com/ro", auto_start=False)
    bkp_dir = tmp_path / "bkp"
    bkp = backup_database(str(bkp_dir))

    # Raise min_writer_schema above current SCHEMA_VERSION
    raw = sqlite3.connect(str(Config().db_path))
    raw.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('min_writer_schema', ?)",
        (str(SCHEMA_VERSION + 1),),
    )
    raw.commit()
    raw.close()

    # Reads succeed
    assert get_job(jid) is not None
    assert len(list_jobs()) >= 1
    assert isinstance(rag_bridge.app_text_transcription_ids(), set)

    # Every write type is refused with SchemaReadOnlyError
    with pytest.raises(SchemaReadOnlyError):
        set_setting("theme", "Dark (Custom)")
    with pytest.raises(SchemaReadOnlyError):
        set_settings_bulk({"theme": "Dark (Custom)"})
    with pytest.raises(SchemaReadOnlyError):
        insert_job("ro-job-2", "url", "https://example.com/2")
    with pytest.raises(SchemaReadOnlyError):
        claim_next_queued_job(worker_id="w1")
    with pytest.raises(SchemaReadOnlyError):
        cancel_job(jid)
    with pytest.raises(SchemaReadOnlyError):
        reconcile_jobs_on_startup(stale_after_seconds=0)
    with pytest.raises(SchemaReadOnlyError):
        add_video("https://example.com/v")
    with pytest.raises(SchemaReadOnlyError):
        restore_database_guarded(str(bkp))


def test_new_newer_user_version_without_min_writer_restriction_stays_usable(tmp_path, monkeypatch):
    """A DB with user_version > SCHEMA_VERSION and min_writer_schema <= SCHEMA_VERSION
    continues to work (RW) without migrating or downgrading."""
    from database import SCHEMA_VERSION, ensure_database_ready

    iso_dir = tmp_path / "iso_fwd"
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso_dir))
    Config._instance = None
    init_database()

    raw = sqlite3.connect(str(Config().db_path))
    raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    raw.commit()
    raw.close()

    assert ensure_database_ready() == SCHEMA_VERSION + 1
    set_setting("whisper_threads", "4")
    assert database.get_setting("whisper_threads") == "4"
    raw = sqlite3.connect(str(Config().db_path))
    assert raw.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1
    raw.close()


def test_defect_min_writer_schema_refuses_write_under_exclusive_lock_over_5s(
    tmp_path, monkeypatch
):
    """EV-865 #1: With min_writer_schema > SCHEMA_VERSION and DB under BEGIN EXCLUSIVE in
    another process for >5 s, _connect must NOT fall back to 0 and allow writes."""
    from database import SCHEMA_VERSION, SchemaReadOnlyError

    iso_dir = tmp_path / "iso_lock_ro"
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso_dir))
    Config._instance = None
    init_database()
    set_setting("theme", "Light (Custom)")

    raw = sqlite3.connect(str(Config().db_path))
    raw.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('min_writer_schema', ?)",
        (str(SCHEMA_VERSION + 1),),
    )
    raw.commit()
    raw.close()

    # Hold BEGIN EXCLUSIVE in a second process for 5.8 s (exceeds SQLite's 5s default timeout)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3, sys, time\n"
            "c = sqlite3.connect(sys.argv[1])\n"
            "c.isolation_level = None\n"
            "c.execute('BEGIN EXCLUSIVE')\n"
            "print('LOCKED', flush=True)\n"
            "time.sleep(5.8)\n"
            "c.execute('ROLLBACK')\n"
            "c.close()\n",
            str(Config().db_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        with pytest.raises((sqlite3.OperationalError, SchemaReadOnlyError)):
            set_setting("theme", "Dark (Custom)")
    finally:
        holder.wait(timeout=10)

    # Confirm nothing was written to DB
    assert database.get_setting("theme") == "Light (Custom)"

    # Also verify invalid min_writer_schema value cannot unlock writes
    raw = sqlite3.connect(str(Config().db_path))
    raw.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('min_writer_schema', 'corrupt_val')"
    )
    raw.commit()
    raw.close()
    with pytest.raises(SchemaReadOnlyError):
        set_setting("theme", "Dark (Custom)")


def test_defect_migration_blocked_and_ro_handled_cleanly_in_cli_main_and_gui(tmp_path, monkeypatch):
    """EV-865 #3: MigrationBlockedError in CLI, main.py, and GUI (plus SchemaReadOnlyError in GUI)
    must show a readable error (dialog in GUI), return non-zero, and never emit a traceback."""
    from datetime import datetime
    from tests.test_job_compat import _create_v2_db

    iso_dir = tmp_path / "iso_mig_blocked"
    iso_dir.mkdir()
    _create_v2_db(iso_dir / "youtube_transcriber.db", [("live-r1", datetime.now().isoformat())])

    env = os.environ.copy()
    env[DATA_DIR_ENV_VAR] = str(iso_dir)
    env["HOME"] = str(tmp_path / "home")
    (tmp_path / "home").mkdir()

    # 1. CLI
    r_cli = subprocess.run(
        [sys.executable, "-m", "cli.main", "jobs", "list"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_cli.returncode != 0
    assert "Traceback" not in r_cli.stderr
    assert "migrar" in (r_cli.stderr + r_cli.stdout).lower()

    # 2. main.py
    r_main = subprocess.run(
        [sys.executable, "main.py", "https://example.com/v1"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_main.returncode != 0
    assert "Traceback" not in r_main.stderr
    assert "migrar" in (r_main.stderr + r_main.stdout).lower()

    # 3. GUI shows messagebox.showerror for MigrationBlockedError and SchemaReadOnlyError (no traceback)
    import gui.app as gui_app_mod

    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso_dir))
    Config._instance = None
    shown = []
    monkeypatch.setattr(
        gui_app_mod,
        "_show_startup_error_dialog",
        lambda title, msg: shown.append((title, msg)),
    )
    with pytest.raises(SystemExit) as exc_mig:
        gui_app_mod.run()
    assert exc_mig.value.code != 0
    assert shown and "migra" in (shown[-1][0] + " " + shown[-1][1]).lower()

    # 4. GUI shows messagebox.showerror for SchemaReadOnlyError
    iso_ro = tmp_path / "iso_gui_ro"
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso_ro))
    Config._instance = None
    init_database()
    raw = sqlite3.connect(str(Config().db_path))
    raw.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('min_writer_schema', ?)",
        (str(database.SCHEMA_VERSION + 1),),
    )
    raw.commit()
    raw.close()

    shown.clear()
    # Force startup check that triggers write (YouTubeTranscriberApp -> init_database)
    monkeypatch.setattr(gui_app_mod, "YouTubeTranscriberApp", lambda root: (_ for _ in ()).throw(
        database.SchemaReadOnlyError("Atualize o aplicativo")
    ))
    monkeypatch.setattr(gui_app_mod.messagebox, "showerror", lambda t, m: shown.append((t, m)))
    with pytest.raises(SystemExit) as exc_ro:
        gui_app_mod.run()
    assert exc_ro.value.code != 0
    assert shown and "atualize" in shown[-1][1].lower()

    # 5. Negative min_writer_schema must be rejected (never treated as 0 / writable)
    iso_neg = tmp_path / "iso_neg_mws"
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso_neg))
    Config._instance = None
    init_database()
    raw_neg = sqlite3.connect(str(Config().db_path))
    raw_neg.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('min_writer_schema', '-1')"
    )
    raw_neg.commit()
    raw_neg.close()
    with pytest.raises(database.SchemaReadOnlyError):
        database._connect()


def test_new_isolated_rejects_external_restore_symlink_db_and_external_auto_backup(
    tmp_path, monkeypatch
):
    """Mutation coverage: restore to external destination, DB as symlink outside isolated root,
    and automatic backup to external directory must all raise IsolatedWriteError."""
    from config import IsolatedWriteError
    from database import restore_database_guarded
    from utils.backup import backup_database, restore_database

    iso_dir = tmp_path / "iso_guard"
    ext_dir = tmp_path / "ext_outside"
    ext_dir.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso_dir))
    Config._instance = None
    init_database()

    bkp_dir = tmp_path / "manual_bkp"
    bkp = backup_database(str(bkp_dir))

    # 1. Restore with destination outside isolated root -> rejected
    with pytest.raises(IsolatedWriteError):
        restore_database_guarded(str(bkp), destination_path=ext_dir / "escaped.db")
    with pytest.raises(IsolatedWriteError):
        restore_database(str(bkp), destination_path=ext_dir / "escaped2.db")

    # 2. Automatic backup targeting outside isolated root -> rejected
    with pytest.raises(IsolatedWriteError):
        backup_database(str(ext_dir), automatic=True)

    # 3. DB file that is a symlink pointing outside isolated root -> rejected on _connect
    ext_db = ext_dir / "real_outside.db"
    ext_db.write_bytes(b"")
    live_db = Path(Config().db_path)
    live_db.unlink()
    live_db.symlink_to(ext_db)
    with pytest.raises(IsolatedWriteError):
        database._connect()

