"""QT-02A tests: job compatibility registry, 6-row matrix, incompatible queue behavior, and v2->v3 migration."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import app.jobs as jobs_mod
import database
from config import Config
from database import (
    ActiveWorkError,
    SCHEMA_VERSION,
    claim_next_queued_job,
    init_database,
    insert_job,
    restore_database_guarded,
)
from utils.backup import backup_database

DATA_DIR_ENV_VAR = "YT_TRANSCRIBER_DATA_DIR"


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    iso = tmp_path / "iso_compat"
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    Config._instance = None
    init_database()
    jobs_mod.set_process_function(None)
    jobs_mod.stop_worker_loop(timeout=2.0)
    if hasattr(jobs_mod, "_stop_event"):
        jobs_mod._stop_event.clear()
    yield tmp_path, iso
    jobs_mod.stop_worker_loop(timeout=2.0)
    jobs_mod.set_process_function(None)
    Config._instance = None


# ===========================================================================
# SECTION A — Defect reproduction tests (fail on pre-QT-02A code)
# ===========================================================================


def test_defect_unknown_input_type_refused_explicitly_not_as_url(monkeypatch):
    """_default_process_job must refuse an unknown input_type with an explicit error,
    never passing it to expand_input_urls as a link."""
    url_expanded = []
    monkeypatch.setattr(
        "core.url_resolver.expand_input_urls",
        lambda urls, **kw: url_expanded.extend(urls) or list(urls),
    )

    jid = "bad-input-type-1"
    insert_job(jid, "convert_media", "/tmp/video.mp4", status="queued")
    job = jobs_mod.get_job(jid)
    res = jobs_mod._default_process_job(job)

    assert url_expanded == [], f"Unknown input_type was treated as URL: {url_expanded}"
    assert res["status"] == "failed"
    assert "desconhecido" in (res.get("error_message") or "").lower()


# ===========================================================================
# SECTION C — New API tests (executor registry, 6-row compat table, v2->v3 migration)
# ===========================================================================


@pytest.mark.parametrize(
    "kind,version,register_pair,expected_claimable",
    [
        ("transcribe", 1, True, True),
        ("transcribe", 2, False, False),
        ("transcribe", 2, True, True),
        ("convert", 2, False, False),
        ("convert", 2, True, True),
        ("unknown_kind", 99, False, False),
    ],
)
def test_new_compatibility_matrix_six_rows(
    monkeypatch, kind, version, register_pair, expected_claimable
):
    """Covers all 6 rows of the Section 2 compatibility matrix."""
    registry = {}
    if register_pair:
        registry[(kind, version)] = jobs_mod._default_process_job
    monkeypatch.setattr(jobs_mod, "REGISTERED_EXECUTORS", registry)

    jid = f"compat-{kind}-{version}-{register_pair}"
    insert_job(jid, "local", "/tmp/a.wav", status="queued", kind=kind, contract_version=version)

    claimed = claim_next_queued_job(
        worker_id="w-compat",
        supported_executors=jobs_mod.get_registered_executors(),
    )
    if expected_claimable:
        assert claimed == jid
    else:
        assert claimed is None
        job = jobs_mod.get_job(jid)
        assert job.status == "queued"
        assert job.compatibility_notice == "precisa de versão mais nova"


def test_new_incompatible_ahead_of_compatible_does_not_block_and_is_cancellable_and_blocks_restore(
    isolated_env, monkeypatch
):
    """An older incompatible job ('future_op', v99) queued ahead of a compatible job (transcribe, v2):
    - is never claimed, stays queued with 'precisa de versão mais nova' in Job/CLI/API
    - does NOT block claiming the compatible job behind it
    - does NOT count in has_active_work(), but DOES block restore_database_guarded
    - CAN be cancelled by the user.
    Also verifies ('convert', 2) IS registered and compatible (QT-05B)."""
    tmp_path, _iso = isolated_env
    assert ("convert", 2) in jobs_mod.REGISTERED_EXECUTORS
    assert ("transcribe", 1) in jobs_mod.REGISTERED_EXECUTORS
    assert ("transcribe", 2) in jobs_mod.REGISTERED_EXECUTORS
    assert ("future_op", 99) not in jobs_mod.REGISTERED_EXECUTORS

    bkp_dir = tmp_path / "bkp"
    bkp = backup_database(str(bkp_dir))

    # Queue incompatible job first (older created_at)
    incompat_id = "incompat-future-1"
    insert_job(incompat_id, "local", "/tmp/conv.mp4", status="queued", kind="future_op", contract_version=99)

    # has_active_work ignores incompatible queued jobs
    assert jobs_mod.has_active_work() is False

    # Restore is STILL blocked by any queued job (including incompatible)
    with pytest.raises(ActiveWorkError):
        restore_database_guarded(str(bkp))

    # Queue compatible job AFTER incompatible job
    compat_id = jobs_mod.create_job(path="/tmp/ok.wav", auto_start=False)
    compat_job = jobs_mod.get_job(compat_id)
    assert compat_job.kind == "transcribe" and compat_job.contract_version == 2
    assert jobs_mod.has_active_work() is True

    # Claiming skips the incompatible job and claims the compatible one
    claimed = claim_next_queued_job(
        worker_id="w-1",
        supported_executors=jobs_mod.get_registered_executors(),
    )
    assert claimed == compat_id

    # Incompatible job still queued with compatibility_notice in to_dict(), CLI, and API
    inc = jobs_mod.get_job(incompat_id)
    assert inc.status == "queued"
    assert inc.to_dict()["compatibility_notice"] == "precisa de versão mais nova"

    # CLI jobs list shows the notice
    from cli import main as cli_main
    import io, contextlib

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli_main.main(["jobs", "list"])
    assert rc == 0
    assert "precisa de versão mais nova" in buf.getvalue()

    # API exposes compatibility_notice
    from fastapi.testclient import TestClient
    from api.main import create_app

    monkeypatch.setenv("API_TOKEN", "")
    client = TestClient(create_app())
    resp = client.get(f"/v1/jobs/{incompat_id}")
    assert resp.status_code == 200
    assert resp.json()["compatibility_notice"] == "precisa de versão mais nova"

    # User can cancel the incompatible job
    assert jobs_mod.cancel_job(incompat_id) is True
    assert jobs_mod.get_job(incompat_id).status == "cancelled"

    # _default_process_job explicitly refuses unknown kind even if invoked directly
    res = jobs_mod._default_process_job(inc)
    assert res["status"] == "failed"

    # Also verify ('convert', 2) IS compatible and has no incompatibility notice
    conv_id = "compat-convert-v2"
    insert_job(conv_id, "local", "/tmp/c.mp4", status="queued", kind="convert", contract_version=2)
    conv_job = jobs_mod.get_job(conv_id)
    assert conv_job.compatibility_notice is None
    assert jobs_mod.is_job_compatible("convert", 2) is True


def _create_v2_db(path: Path, running_rows: list[tuple[str, str | None]]) -> None:
    """Create a realistic schema v2 database (without v3 columns or app_meta)."""
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT UNIQUE NOT NULL,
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
            video_id INTEGER,
            language TEXT,
            full_text TEXT,
            segments_json TEXT,
            word_count INTEGER,
            duration_seconds REAL,
            model_used TEXT,
            audio_hash TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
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
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            started_at TIMESTAMP,
            finished_at TIMESTAMP,
            result_json TEXT,
            worker_id TEXT,
            heartbeat_at TIMESTAMP,
            options_json TEXT,
            log_position INTEGER
        );
        PRAGMA user_version = 2;
        """
    )
    for jid, hb in running_rows:
        conn.execute(
            "INSERT INTO jobs (id, status, input_type, input_value, worker_id, heartbeat_at) "
            "VALUES (?, 'running', 'url', 'https://example.com/old', 'old-w', ?)",
            (jid, hb),
        )
    conn.commit()
    conn.close()


@pytest.mark.parametrize("case", ["zero", "one_stale", "many_stale", "one_valid_hb"])
def test_new_migration_v2_to_v3_and_idempotency(tmp_path, monkeypatch, case):
    """Test v2->v3 migration with 0, 1 stale, many stale, and 1 live-heartbeat running job,
    plus idempotency on repeated init_database()."""
    iso = tmp_path / f"mig_{case}"
    iso.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    Config._instance = None
    cfg = Config()

    stale_hb = (datetime.now() - timedelta(seconds=600)).isoformat()
    fresh_hb = datetime.now().isoformat()

    if case == "zero":
        rows = []
    elif case == "one_stale":
        rows = [("r1", stale_hb)]
    elif case == "many_stale":
        rows = [("r1", stale_hb), ("r2", None), ("r3", stale_hb)]
    else:
        rows = [("r_live", fresh_hb)]

    _create_v2_db(cfg.db_path, rows)

    if case == "one_valid_hb":
        from database import MigrationBlockedError

        with pytest.raises(MigrationBlockedError):
            init_database()
        # Transaction rolled back: user_version is still 2 and job is still running
        conn = sqlite3.connect(str(cfg.db_path))
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute("SELECT status FROM jobs WHERE id = 'r_live'").fetchone()[0] == "running"
        conn.close()
        return

    assert init_database() == SCHEMA_VERSION
    # Repeated migration is idempotent
    assert init_database() == SCHEMA_VERSION

    conn = sqlite3.connect(str(cfg.db_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT value FROM app_meta WHERE key = 'min_writer_schema'").fetchone()[0] == str(SCHEMA_VERSION)
    if rows:
        statuses = {r[0] for r in conn.execute("SELECT status FROM jobs").fetchall()}
        assert statuses == {"failed"}
    # Partial unique index exists
    idx = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_jobs_single_running'"
    ).fetchone()
    assert idx is not None
    conn.close()


def test_new_real_worker_loop_never_claims_unknown_job_and_claims_convert():
    """Mutation coverage: the REAL _worker_loop must skip incompatible ('future_op', 99) jobs
    and claim/run compatible ('transcribe', 2) and ('convert', 2) jobs."""
    import threading

    incompat_id = "loop-future-1"
    insert_job(incompat_id, "local", "/tmp/c.mp4", status="queued", kind="future_op", contract_version=99)

    ran = []
    done_ev = threading.Event()

    def proc_fn(job):
        ran.append((job.id, job.kind, job.contract_version))
        if len(ran) >= 2:
            done_ev.set()
        return {"status": "done", "expanded_count": 1}

    jobs_mod.set_process_function(proc_fn)
    compat_id = jobs_mod.create_job(path="/tmp/ok.wav", auto_start=False)
    conv_id = "loop-convert-compat-1"
    insert_job(conv_id, "local", "/tmp/c2.mp4", status="queued", kind="convert", contract_version=2)

    jobs_mod.start_worker_loop()
    try:
        assert done_ev.wait(timeout=5.0), "Worker loop did not run compatible jobs"
        # Give loop one extra cycle to ensure it does not pick up incompat_id afterwards
        import time

        time.sleep(0.35)
    finally:
        jobs_mod.stop_worker_loop(timeout=2.0)

    assert (compat_id, "transcribe", 2) in ran
    assert (conv_id, "convert", 2) in ran
    assert all(jid != incompat_id for jid, _, _ in ran), f"Unexpected jobs run by _worker_loop: {ran}"
    inc = jobs_mod.get_job(incompat_id)
    assert inc.status == "queued"
    assert inc.started_at is None
    assert inc.compatibility_notice == "precisa de versão mais nova"

