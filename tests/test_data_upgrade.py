"""Tests for utils/data_upgrade.py (contract section 2 & event 712 recommendation)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from config import DATA_DIR_ENV_VAR
from utils.data_upgrade import (
    DataUpgradeError,
    LEGACY_DB_NAME,
    LEGACY_RAG_DB_NAME,
    STAGING_DIR_NAME,
    UPGRADE_META_NAME,
    run_data_upgrade,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _seed_legacy_home(home_dir: Path, *, portable: bool = False) -> Path:
    """Create a realistic v1/v3 legacy data dir with DB, RAG SQLite, manifest, corpus, and rag_writer.lock."""
    legacy_root = (home_dir / "data") if portable else (home_dir / ".youtube_transcriber")
    legacy_root.mkdir(parents=True, exist_ok=True)

    # Main DB (schema v3 with 1 video, 1 transcription, 1 pending queue item)
    db_path = legacy_root / LEGACY_DB_NAME
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO settings (key, value) VALUES ('theme', 'Dark (Custom)');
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
        INSERT INTO videos (id, url, video_id, title, source_site)
        VALUES (1, 'https://www.youtube.com/watch?v=upg1', 'upg1', 'Upgrade Test', 'youtube');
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
        INSERT INTO transcriptions (id, video_id, full_text, language, model)
        VALUES (1, 1, 'Texto legado para migracao.', 'pt', 'small');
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
        INSERT INTO queue (id, url, priority, status) VALUES (1, 'https://example.com/queued-v1', 0, 'pending');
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

    # RAG corpus, manifest, sqlite DB (with embeddings blob untouched), and lock file
    corpus_dir = legacy_root / "rag_corpus"
    corpus_dir.mkdir(parents=True, exist_ok=True)
    doc_file = corpus_dir / "t_1.md"
    doc_file.write_text("# Upgrade Test\nTexto legado para migracao.\n", encoding="utf-8")

    manifest = legacy_root / "rag_manifest.jsonl"
    manifest.write_text(
        json.dumps({"transcription_id": 1, "source_path": str(doc_file.resolve())}) + "\n",
        encoding="utf-8",
    )
    (legacy_root / "rag_writer.lock").write_text("stale-lock\n", encoding="utf-8")

    rag_db = legacy_root / LEGACY_RAG_DB_NAME
    rconn = sqlite3.connect(str(rag_db))
    rconn.executescript(
        """
        CREATE TABLE documents (id INTEGER PRIMARY KEY, source_path TEXT, title TEXT);
        CREATE TABLE embeddings (doc_id INTEGER PRIMARY KEY, vec BLOB);
        """
    )
    rconn.execute(
        "INSERT INTO documents (id, source_path, title) VALUES (1, ?, 'Upgrade Test')",
        (str(doc_file.resolve()),),
    )
    rconn.execute("INSERT INTO embeddings (doc_id, vec) VALUES (1, ?)", (b"\x01\x02\x03\x04",))
    rconn.commit()
    rconn.close()

    return legacy_root


def _run_upgrade_subprocess(home_dir: Path, *extra_args, env_extra=None, cwd=None):
    env = os.environ.copy()
    env["HOME"] = str(home_dir)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.pop(DATA_DIR_ENV_VAR, None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "utils.data_upgrade", *extra_args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_new_upgrade_dry_run_does_not_write_and_refuses_isolated_env(tmp_path):
    home = tmp_path / "home_dry"
    home.mkdir()
    legacy = _seed_legacy_home(home)
    db_hash_before = _sha256(legacy / LEGACY_DB_NAME)

    # Dry-run writes nothing
    r = _run_upgrade_subprocess(home)
    assert r.returncode == 0
    assert "Simulação" in r.stdout
    assert not (legacy / "v2").exists()
    assert _sha256(legacy / LEGACY_DB_NAME) == db_hash_before

    # Refuses when YT_TRANSCRIBER_DATA_DIR is set
    r_iso = _run_upgrade_subprocess(home, "--executar", env_extra={DATA_DIR_ENV_VAR: str(tmp_path / "iso")})
    assert r_iso.returncode != 0
    assert DATA_DIR_ENV_VAR in r_iso.stderr


@pytest.mark.parametrize(
    "stop_step",
    ["staging_created", "backup_done", "copy_done", "migrate_done", "fsync_done"],
)
def test_new_upgrade_sigkill_before_rename_leaves_legacy_identical_and_recovers(tmp_path, stop_step):
    """SIGKILL at every step before rename leaves legacy DB bytes & permissions unchanged,
    and a subsequent run cleans our marked staging dir and succeeds."""
    home = tmp_path / f"home_kill_{stop_step}"
    home.mkdir()
    legacy = _seed_legacy_home(home)
    legacy_db = legacy / LEGACY_DB_NAME
    hash_before = _sha256(legacy_db)
    mode_before = stat.S_IMODE(legacy_db.stat().st_mode)

    r_kill = _run_upgrade_subprocess(
        home, "--executar", env_extra={"YT_UPGRADE_STOP_AFTER_STEP": stop_step}
    )
    assert r_kill.returncode != 0  # killed by SIGKILL (-9)
    assert not (legacy / "v2").exists()
    assert _sha256(legacy_db) == hash_before
    assert stat.S_IMODE(legacy_db.stat().st_mode) == mode_before

    # Next run cleans marked staging and completes cleanly
    r_ok = _run_upgrade_subprocess(home, "--executar")
    assert r_ok.returncode == 0, r_ok.stderr
    assert (legacy / "v2" / LEGACY_DB_NAME).is_file()
    assert (stat.S_IMODE(legacy_db.stat().st_mode) & 0o222) == 0


def test_new_upgrade_sigkill_between_rename_and_protection_resumes_and_detects_source_change(tmp_path):
    """Event 712: SIGKILL after rename and before read-only lock:
    - Repeat completes ONLY protection without re-migrating.
    - If source DB changed after copy, refuses without overwriting either DB."""
    # Case A: unmodified source -> completes protection only
    home_a = tmp_path / "home_after_rename_ok"
    home_a.mkdir()
    legacy_a = _seed_legacy_home(home_a)
    legacy_db_a = legacy_a / LEGACY_DB_NAME

    r_kill = _run_upgrade_subprocess(
        home_a, "--executar", env_extra={"YT_UPGRADE_STOP_AFTER_STEP": "renamed"}
    )
    assert r_kill.returncode != 0
    assert (legacy_a / "v2" / LEGACY_DB_NAME).is_file()
    assert (stat.S_IMODE(legacy_db_a.stat().st_mode) & 0o222) != 0  # still writable!

    v2_mtime_before = (legacy_a / "v2" / LEGACY_DB_NAME).stat().st_mtime_ns
    r_resume = _run_upgrade_subprocess(home_a, "--executar")
    assert r_resume.returncode == 0, r_resume.stderr
    assert "sem refazer a migração" in r_resume.stdout.lower()
    assert (stat.S_IMODE(legacy_db_a.stat().st_mode) & 0o222) == 0
    assert (legacy_a / "v2" / LEGACY_DB_NAME).stat().st_mtime_ns == v2_mtime_before

    # Repeat once completed -> nothing to do + unlock hint
    r_repeat = _run_upgrade_subprocess(home_a, "--executar")
    assert r_repeat.returncode == 0
    assert "nada a fazer" in r_repeat.stdout.lower()
    assert "chmod u+w" in r_repeat.stdout

    # Case B: source DB modified after rename -> refuses without overwriting either
    home_b = tmp_path / "home_after_rename_dirty"
    home_b.mkdir()
    legacy_b = _seed_legacy_home(home_b)
    legacy_db_b = legacy_b / LEGACY_DB_NAME

    r_kill_b = _run_upgrade_subprocess(
        home_b, "--executar", env_extra={"YT_UPGRADE_STOP_AFTER_STEP": "renamed"}
    )
    assert r_kill_b.returncode != 0
    # Mutate legacy DB after copy
    c = sqlite3.connect(str(legacy_db_b))
    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('theme', 'Light (Custom)')")
    c.commit()
    c.close()

    v2_hash_b = _sha256(legacy_b / "v2" / LEGACY_DB_NAME)
    r_conflict = _run_upgrade_subprocess(home_b, "--executar")
    assert r_conflict.returncode != 0
    assert "alterado depois" in r_conflict.stderr.lower()
    assert _sha256(legacy_b / "v2" / LEGACY_DB_NAME) == v2_hash_b


def test_new_upgrade_guards_disk_full_running_process_foreign_staging_and_foreign_v2(tmp_path, monkeypatch):
    # 1. Disk full
    h1 = tmp_path / "h_disk"
    h1.mkdir()
    _seed_legacy_home(h1)
    monkeypatch.setenv("HOME", str(h1))
    monkeypatch.delenv(DATA_DIR_ENV_VAR, raising=False)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(1000, 999, 1))
    with pytest.raises(DataUpgradeError, match="Espaço livre insuficiente"):
        run_data_upgrade(execute=True)

    # 2. Running app process detected + unreadable user python process requires explicit confirmation
    monkeypatch.undo()
    h2 = tmp_path / "h_proc"
    h2.mkdir()
    _seed_legacy_home(h2)
    monkeypatch.setenv("HOME", str(h2))
    monkeypatch.delenv(DATA_DIR_ENV_VAR, raising=False)
    monkeypatch.setattr(
        "utils.data_upgrade._detect_running_app_processes",
        lambda: (True, [(12345, "python3 /home/u/.local/opt/down-youtube-app/gui/app.py")], []),
    )
    with pytest.raises(DataUpgradeError, match="processos do aplicativo"):
        run_data_upgrade(execute=True)

    monkeypatch.setattr(
        "utils.data_upgrade._detect_running_app_processes",
        lambda: (True, [], [54321]),
    )
    with pytest.raises(DataUpgradeError, match="confirmar-processos-fechados"):
        run_data_upgrade(execute=True)

    # 3. Foreign staging directory (no marker) -> refused and NOT deleted
    monkeypatch.undo()
    h3 = tmp_path / "h_foreign_stg"
    h3.mkdir()
    leg3 = _seed_legacy_home(h3)
    foreign_stg = leg3 / STAGING_DIR_NAME
    foreign_stg.mkdir()
    (foreign_stg / "precious.txt").write_text("keep", encoding="utf-8")
    r3 = _run_upgrade_subprocess(h3, "--executar")
    assert r3.returncode != 0
    assert (foreign_stg / "precious.txt").is_file()

    # 4. Existing v2 not created by command -> refused and untouched
    h4 = tmp_path / "h_foreign_v2"
    h4.mkdir()
    leg4 = _seed_legacy_home(h4)
    (leg4 / "v2").mkdir()
    (leg4 / "v2" / "manual.txt").write_text("keep", encoding="utf-8")
    r4 = _run_upgrade_subprocess(h4, "--executar")
    assert r4.returncode != 0
    assert (leg4 / "v2" / "manual.txt").is_file()


def test_new_upgrade_portable_mode_and_rag_path_rewrite_without_duplicates(tmp_path):
    """Portable mode upgrades data/ -> data/v2/, rewrites RAG paths without touching embeddings,
    skips rag_writer.lock, and allows reindex/delete without duplicate documents."""
    port_app = tmp_path / "portable_app"
    port_app.mkdir()
    (port_app / "portable.flag").write_text("1", encoding="utf-8")
    legacy = _seed_legacy_home(port_app, portable=True)

    r = _run_upgrade_subprocess(tmp_path / "unused_home", "--executar", cwd=port_app)
    assert r.returncode == 0, r.stderr

    v2_dir = legacy / "v2"
    assert (v2_dir / LEGACY_DB_NAME).is_file()
    assert not (v2_dir / "rag_writer.lock").exists()

    # Manifest and RAG SQLite source_path rewritten to v2, embeddings blob identical
    manifest_text = (v2_dir / "rag_manifest.jsonl").read_text(encoding="utf-8")
    assert str(v2_dir.resolve()) in manifest_text
    assert str((legacy / "rag_corpus").resolve()) not in manifest_text

    rconn = sqlite3.connect(str(v2_dir / LEGACY_RAG_DB_NAME))
    sp = rconn.execute("SELECT source_path FROM documents WHERE id = 1").fetchone()[0]
    vec = rconn.execute("SELECT vec FROM embeddings WHERE doc_id = 1").fetchone()[0]
    rconn.close()
    assert sp.startswith(str(v2_dir.resolve()))
    assert vec == b"\x01\x02\x03\x04"

    # Deleting by rewritten path finds the exact document (no stale path mismatch)
    rconn = sqlite3.connect(str(v2_dir / LEGACY_RAG_DB_NAME))
    cur = rconn.execute("DELETE FROM documents WHERE source_path = ?", (sp,))
    assert cur.rowcount == 1
    rconn.commit()
    rconn.close()


# ===========================================================================
# EV-873 DEFECT TESTS (fail on pre-r2 snapshot by behavior, pass after r2)
# ===========================================================================


def test_defect_process_detection_real_installed_cli_api_uvicorn_and_ignores_shell(tmp_path):
    """EV-873 #1: Real OS processes (no cmdline mock):
    - '<python> main.py' with cwd in installed app dir -> detected
    - '<python> main.py serve' with cwd in installed app dir -> detected
    - '<python> -m cli.main' / '<python> -m api.main' -> detected
    - 'uvicorn api.main:app' -> detected
    - 'sh -c ... main.py cli.main uvicorn api.main:app' -> IGNORED (not confused with shell/grep/editor)."""
    import time

    home = tmp_path / "home_real_procs"
    home.mkdir()
    _seed_legacy_home(home)

    # Create a fake installed app dir mimicking ~/.local/opt/down-youtube-app
    fake_app = tmp_path / "down-youtube-app"
    fake_app.mkdir()
    (fake_app / "database.py").write_text("# marker\n", encoding="utf-8")
    (fake_app / "app").mkdir()
    (fake_app / "app" / "jobs.py").write_text("# marker\n", encoding="utf-8")
    (fake_app / "main.py").write_text("import time; time.sleep(30)\n", encoding="utf-8")
    (fake_app / "cli").mkdir()
    (fake_app / "cli" / "__init__.py").write_text("", encoding="utf-8")
    (fake_app / "cli" / "main.py").write_text("import time; time.sleep(30)\n", encoding="utf-8")
    (fake_app / "api").mkdir()
    (fake_app / "api" / "__init__.py").write_text("", encoding="utf-8")
    (fake_app / "api" / "main.py").write_text("import time; time.sleep(30)\n", encoding="utf-8")
    # Real uvicorn script executable
    # Outside tmp_path: its default name has "pytest", and pytest processes are ignored on purpose.
    uv_dir = tempfile.TemporaryDirectory(prefix="down-youtube-uvicorn-")
    uv_bin = Path(uv_dir.name) / "uvicorn"
    uv_bin.write_text(f"#!{sys.executable}\nimport time; time.sleep(30)\n", encoding="utf-8")
    uv_bin.chmod(0o755)

    base_env = os.environ.copy()
    base_env["HOME"] = str(home)
    base_env.pop(DATA_DIR_ENV_VAR, None)
    base_env["PYTHONPATH"] = str(fake_app)

    cases = [
        ("installed_main_py", [sys.executable, "main.py"], fake_app),
        ("installed_main_serve", [sys.executable, "main.py", "serve"], fake_app),
        ("module_cli_main", [sys.executable, "-m", "cli.main"], fake_app),
        ("module_api_main", [sys.executable, "-m", "api.main"], fake_app),
        ("uvicorn_api_main", [str(uv_bin), "api.main:app"], fake_app),
    ]

    for label, cmd, proc_cwd in cases:
        p = subprocess.Popen(cmd, cwd=str(proc_cwd), env=base_env)
        try:
            time.sleep(0.25)
            r = _run_upgrade_subprocess(home, "--executar")
            assert r.returncode != 0, f"Case {label} was NOT detected! stdout={r.stdout}"
            assert "processos do aplicativo" in r.stderr.lower(), f"Case {label} wrong err: {r.stderr}"
        finally:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=3)

    # Non-app shell process mentioning the same names MUST NOT trigger false positive
    shell_p = subprocess.Popen(
        ["/bin/sh", "-c", "sleep 30 # main.py cli.main api.main uvicorn api.main:app down-youtube-app"],
        cwd=str(fake_app),
        env=base_env,
    )
    try:
        time.sleep(0.2)
        r_ok = _run_upgrade_subprocess(home, "--executar")
        assert r_ok.returncode == 0, f"Shell process caused false positive: {r_ok.stderr}"
    finally:
        shell_p.terminate()
        shell_p.wait(timeout=3)


def test_defect_resume_protection_checks_rag_db_and_wal_changes(tmp_path):
    """EV-873 #6: Resuming protection after SIGKILL post-rename MUST detect changes in
    youtube_rag.sqlite AND uncheckpointed WAL changes in either DB, refusing without protecting."""
    # Case A: youtube_rag.sqlite modified after rename
    home_rag = tmp_path / "home_rag_dirty"
    home_rag.mkdir()
    leg_rag = _seed_legacy_home(home_rag)
    r_k = _run_upgrade_subprocess(home_rag, "--executar", env_extra={"YT_UPGRADE_STOP_AFTER_STEP": "renamed"})
    assert r_k.returncode != 0

    rc = sqlite3.connect(str(leg_rag / LEGACY_RAG_DB_NAME))
    rc.execute("INSERT INTO documents (id, source_path, title) VALUES (99, '/tmp/new.md', 'New')")
    rc.commit()
    rc.close()

    r_res = _run_upgrade_subprocess(home_rag, "--executar")
    assert r_res.returncode != 0, f"RAG DB change after rename was NOT detected: {r_res.stdout}"
    assert "memória" in r_res.stderr.lower() or "youtube_rag" in r_res.stderr.lower()
    # Must NOT have marked legacy DBs read-only
    assert (stat.S_IMODE((leg_rag / LEGACY_DB_NAME).stat().st_mode) & 0o222) != 0

    # Case B: uncheckpointed WAL write on main DB after rename
    home_wal = tmp_path / "home_wal_dirty"
    home_wal.mkdir()
    leg_wal = _seed_legacy_home(home_wal)
    c_wal = sqlite3.connect(str(leg_wal / LEGACY_DB_NAME))
    c_wal.execute("PRAGMA journal_mode=WAL")
    c_wal.commit()
    c_wal.close()

    r_k2 = _run_upgrade_subprocess(home_wal, "--executar", env_extra={"YT_UPGRADE_STOP_AFTER_STEP": "renamed"})
    assert r_k2.returncode != 0

    # Hold a reader so WAL is not auto-checkpointed, write a row into WAL
    reader = sqlite3.connect(str(leg_wal / LEGACY_DB_NAME))
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM settings").fetchone()
    writer = sqlite3.connect(str(leg_wal / LEGACY_DB_NAME))
    writer.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('wal_probe', '1')")
    writer.commit()
    writer.close()
    try:
        wal_file = Path(str(leg_wal / LEGACY_DB_NAME) + "-wal")
        assert wal_file.exists() and wal_file.stat().st_size > 0
        r_res2 = _run_upgrade_subprocess(home_wal, "--executar")
        assert r_res2.returncode != 0, f"Uncheckpointed WAL write was NOT detected: {r_res2.stdout}"
        assert (stat.S_IMODE((leg_wal / LEGACY_DB_NAME).stat().st_mode) & 0o222) != 0
    finally:
        reader.rollback()
        reader.close()


def test_defect_upgrade_copies_real_rag_index_queue_and_backfill_report(tmp_path):
    """EV-873 #7: Upgrade copies rag_index_queue.jsonl and rag_backfill_report.json,
    rewrites absolute paths in them, and includes them in disk-space estimation."""
    from utils.data_upgrade import _estimate_legacy_bytes

    home = tmp_path / "home_rag_files"
    home.mkdir()
    leg = _seed_legacy_home(home)
    old_prefix = str(leg.resolve())

    (leg / "rag_index_queue.jsonl").write_text(
        json.dumps({"transcription_id": 1, "op": "index", "path": f"{old_prefix}/rag_corpus/t_1.md"}) + "\n",
        encoding="utf-8",
    )
    (leg / "rag_backfill_report.json").write_text(
        json.dumps({"corpus": f"{old_prefix}/rag_corpus", "indexed": 1}) + "\n",
        encoding="utf-8",
    )

    est = _estimate_legacy_bytes(leg)
    assert est >= (leg / "rag_index_queue.jsonl").stat().st_size + (leg / "rag_backfill_report.json").stat().st_size

    r = _run_upgrade_subprocess(home, "--executar")
    assert r.returncode == 0, r.stderr
    v2 = leg / "v2"
    assert (v2 / "rag_index_queue.jsonl").is_file()
    assert (v2 / "rag_backfill_report.json").is_file()
    v2_prefix = str(v2.resolve())
    assert v2_prefix in (v2 / "rag_index_queue.jsonl").read_text(encoding="utf-8")
    assert v2_prefix in (v2 / "rag_backfill_report.json").read_text(encoding="utf-8")

