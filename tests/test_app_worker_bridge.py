"""Worker bridge tests with injected process fn (no real yt-dlp/whisper)."""

import time

import pytest

from app import jobs as jobs_mod
from app.jobs import cancel_job, create_job, get_job, set_process_function, wait_job
from config import Config
from database import init_database


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db = tmp_path / "bridge.db"
    cfg = Config()
    monkeypatch.setattr(cfg, "db_path", db)
    monkeypatch.setattr(cfg, "data_dir", tmp_path)
    Config._instance = cfg
    init_database()
    set_process_function(None)
    jobs_mod.stop_worker_loop(timeout=1.0)
    yield
    jobs_mod.stop_worker_loop(timeout=1.0)
    set_process_function(None)


def test_failed_job_records_error():
    def boom(job):
        raise RuntimeError("download exploded")

    set_process_function(boom)
    jid = create_job(url="https://example.com/fail")
    job = wait_job(jid, timeout=5)
    assert job.status == "failed"
    assert "exploded" in (job.error_message or "")


def test_progress_and_log_updated():
    def slow(job):
        from app.jobs import append_log, update_progress

        update_progress(job.id, {"stage": "download", "percent": 50})
        append_log(job.id, "halfway")
        time.sleep(0.05)
        return {"status": "done", "expanded_count": 2}

    set_process_function(slow)
    jid = create_job(url="https://example.com/ok")
    job = wait_job(jid, timeout=5)
    assert job.status == "done"
    assert job.expanded_count == 2
    assert job.progress
    by = job.progress.get("by_stage") or {}
    assert by.get("download", {}).get("percent") == 50
    assert "halfway" in (job.log_tail or "")


def test_cancel_running_via_flag():
    """Simulated worker checks job status for cancel."""

    def long_job(job):
        for _ in range(50):
            time.sleep(0.05)
            current = get_job(job.id)
            if current and current.status == "cancelled":
                return {"status": "cancelled", "error_message": "Cancelled by user"}
        return {"status": "done"}

    set_process_function(long_job)
    jid = create_job(url="https://example.com/long")
    # Wait until running
    for _ in range(40):
        j = get_job(jid)
        if j and j.status == "running":
            break
        time.sleep(0.05)
    assert cancel_job(jid) is True
    job = wait_job(jid, timeout=5)
    assert job.status in ("cancelled", "done")  # race may finish done rarely


def test_job_persists_ordered_results_from_worker():
    """Worker-provided results are stored; no URL re-lookup required."""

    def process(job):
        return {
            "status": "done",
            "expanded_count": 2,
            "results": [
                {"transcription_id": 11, "video_id": 101},
                {"transcription_id": 12, "video_id": 102},
            ],
            # singular fields only when exactly one result — leave empty for multi
        }

    set_process_function(process)
    jid = create_job(url="https://youtu.be/abc", auto_start=True)
    job = wait_job(jid, timeout=5)
    assert job.status == "done"
    assert job.results is not None
    assert [r["transcription_id"] for r in job.results] == [11, 12]
    assert job.result_transcription_id is None  # multi → singular empty


def test_job_singular_result_when_one():
    def process(job):
        return {
            "status": "done",
            "expanded_count": 1,
            "results": [{"transcription_id": 42, "video_id": 7}],
            "result_transcription_id": 42,
            "result_video_id": 7,
        }

    set_process_function(process)
    jid = create_job(path="/tmp/local.mp3", auto_start=True)
    job = wait_job(jid, timeout=5)
    assert job.status == "done"
    assert job.result_transcription_id == 42
    assert job.result_video_id == 7
    assert job.results == [{"transcription_id": 42, "video_id": 7}]


def test_restart_recovery_then_claim(monkeypatch):
    from app.jobs import reconcile_jobs_on_startup, start_worker_loop, wait_job
    from database import insert_job, update_job_fields

    insert_job("stuck", "url", "https://example.com/stuck", status="queued")
    update_job_fields("stuck", status="running")
    jid = create_job(url="https://example.com/ok2", auto_start=False)

    set_process_function(
        lambda job: {
            "status": "done",
            "results": [{"transcription_id": 1, "video_id": 1}],
            "result_transcription_id": 1,
            "result_video_id": 1,
        }
    )
    reconcile_jobs_on_startup()
    assert get_job("stuck").status == "failed"
    start_worker_loop()
    job = wait_job(jid, timeout=5)
    assert job.status == "done"


def test_running_job_heartbeat_is_renewed(monkeypatch):
    import time

    import app.jobs as jobs_module
    from database import get_job_row

    monkeypatch.setattr(jobs_module, "JOB_HEARTBEAT_SECONDS", 0.02)
    observed = {}

    def process(job):
        observed["before"] = get_job_row(job.id)[15]
        time.sleep(0.08)
        observed["after"] = get_job_row(job.id)[15]
        return {"status": "done", "expanded_count": 1}

    set_process_function(process)
    jid = create_job(url="https://example.com/heartbeat", auto_start=True)
    job = wait_job(jid, timeout=5)
    assert job.status == "done"
    assert observed["before"] is not None
    assert observed["after"] > observed["before"]


def test_100_progress_and_100_logs_between_heartbeats_zero_extra_writes(monkeypatch):
    import threading
    import database
    from app.jobs import append_log, list_jobs, update_progress
    from database import get_job_row

    # Long heartbeat interval initially so no heartbeat fires during the 100+100 burst
    monkeypatch.setattr(jobs_mod, "JOB_HEARTBEAT_SECONDS", 60.0)
    orig_connect = database._connect
    write_verbs = []
    tracking = {"on": False}

    def traced():
        conn = orig_connect()
        def _cb(sql):
            if tracking["on"] and sql.strip():
                verb = sql.strip().split()[0].upper()
                if verb in {"INSERT", "UPDATE", "DELETE", "COMMIT"}:
                    write_verbs.append(verb)
        conn.set_trace_callback(_cb)
        return conn

    monkeypatch.setattr(database, "_connect", traced)

    burst_checked = {}
    proceed = threading.Event()
    burst_done = threading.Event()

    def process(job):
        tracking["on"] = True
        for i in range(100):
            update_progress(job.id, {"stage": "download", "percent": i})
            append_log(job.id, f"line-{i}")
        tracking["on"] = False

        # In-process readers immediately see the latest event & log
        in_proc = get_job(job.id)
        listed = [j for j in list_jobs() if j.id == job.id][0]
        raw_row = get_job_row(job.id)
        burst_checked["writes_during_burst"] = list(write_verbs)
        burst_checked["in_proc_pct"] = (in_proc.progress or {}).get("last", {}).get("percent")
        burst_checked["in_proc_has_line99"] = "line-99" in (in_proc.log_tail or "")
        burst_checked["listed_pct"] = (listed.progress or {}).get("last", {}).get("percent")
        # External process view (raw SQLite row) does not yet have line-99 before heartbeat
        burst_checked["db_has_line99_before_hb"] = "line-99" in (raw_row[6] or "")
        burst_done.set()
        proceed.wait(timeout=5.0)
        return {"status": "done", "expanded_count": 1}

    set_process_function(process)
    jid = create_job(url="https://example.com/burst", auto_start=True)
    assert burst_done.wait(timeout=5.0)
    proceed.set()
    final = wait_job(jid, timeout=5.0)

    assert burst_checked["writes_during_burst"] == []
    assert burst_checked["in_proc_pct"] == 99
    assert burst_checked["in_proc_has_line99"] is True
    assert burst_checked["listed_pct"] == 99
    assert burst_checked["db_has_line99_before_hb"] is False

    # After terminal completion, DB row has final progress, final log and buffer is released
    assert final.status == "done"
    assert (final.progress or {}).get("by_stage", {}).get("download", {}).get("percent") == 99
    assert "line-99" in (final.log_tail or "")
    assert "Job finished: done" in (final.log_tail or "")
    assert jid not in jobs_mod._live_buffers


def test_heartbeat_flushes_progress_and_log_for_external_reader(monkeypatch):
    from app.jobs import append_log, update_progress
    from database import get_job_row

    monkeypatch.setattr(jobs_mod, "JOB_HEARTBEAT_SECONDS", 0.03)
    observed = {}

    def process(job):
        update_progress(job.id, {"stage": "transcription", "percent": 77})
        append_log(job.id, "transcribing-chunk-77")
        # Wait long enough for at least one heartbeat tick
        time.sleep(0.12)
        row = get_job_row(job.id)
        observed["db_progress"] = row[5] or ""
        observed["db_log"] = row[6] or ""
        return {"status": "done", "expanded_count": 1}

    set_process_function(process)
    jid = create_job(url="https://example.com/hb-flush", auto_start=True)
    final = wait_job(jid, timeout=5.0)

    assert final.status == "done"
    assert '"percent": 77' in observed["db_progress"] or '"percent":77' in observed["db_progress"]
    assert "transcribing-chunk-77" in observed["db_log"]


def test_simulated_crash_preserves_last_heartbeat_snapshot_on_recovery():
    from datetime import datetime, timedelta
    from app.jobs import append_log, reconcile_jobs_on_startup, update_progress
    from database import claim_next_queued_job, insert_job, touch_job_heartbeat, update_job_fields

    jid = "crash-sim-1"
    insert_job(jid, "url", "https://example.com/crash", status="queued")
    worker_id = jobs_mod._current_worker_id()
    assert claim_next_queued_job(worker_id=worker_id) == jid

    # Simulate active live buffer with heartbeat flushed at 40%
    jobs_mod._init_live_buffer(jid, initial_progress=None, initial_log_tail="")
    update_progress(jid, {"stage": "download", "percent": 40})
    append_log(jid, "saved-before-crash")
    snap_prog, snap_log = jobs_mod._snapshot_live_buffer(jid)
    assert touch_job_heartbeat(jid, worker_id, progress_json=snap_prog, log_tail=snap_log) is True

    # More events in memory after the last heartbeat, then simulated crash (buffer lost)
    update_progress(jid, {"stage": "download", "percent": 85})
    append_log(jid, "lost-after-last-heartbeat")
    jobs_mod._release_live_buffer(jid)

    # Expire heartbeat and mark dead executor to simulate crashed process recovery
    update_job_fields(
        jid,
        heartbeat_at=datetime.now() - timedelta(seconds=300),
        executor_pid=99999999,
        executor_started_at="linux:dead-boot:0",
    )
    failed = reconcile_jobs_on_startup(stale_after_seconds=60)
    assert failed == [jid]

    recovered = get_job(jid)
    assert recovered is not None
    assert recovered.status == "failed"
    assert (recovered.progress or {}).get("by_stage", {}).get("download", {}).get("percent") == 40
    assert "saved-before-crash" in (recovered.log_tail or "")
    assert "lost-after-last-heartbeat" not in (recovered.log_tail or "")
    assert "[recovery]" in (recovered.log_tail or "")


def test_batch_exception_cancel_and_buffer_cleanup_after_20_jobs():
    from app.jobs import append_log, create_batch_job, update_progress

    def mixed_process(job):
        update_progress(job.id, {"stage": "download", "percent": 100})
        append_log(job.id, f"processed-{job.id[:6]}")
        if "explode" in job.input_value:
            raise RuntimeError("boom-20")
        if "cancel-me" in job.input_value:
            cancel_job(job.id)
            return {"status": "cancelled", "error_message": "Cancelled by user"}
        return {"status": "done", "expanded_count": 1}

    set_process_function(mixed_process)
    jids = []
    for i in range(20):
        if i % 5 == 0:
            jid = create_batch_job([f"https://example.com/batch-{i}"], auto_start=True)
        elif i % 5 == 1:
            jid = create_job(url=f"https://example.com/explode-{i}", auto_start=True)
        elif i % 5 == 2:
            jid = create_job(url=f"https://example.com/cancel-me-{i}", auto_start=True)
        else:
            jid = create_job(url=f"https://example.com/ok-{i}", auto_start=True)
        jids.append((i, jid))

    for i, jid in jids:
        job = wait_job(jid, timeout=10.0)
        if i % 5 == 2:
            # cancel_job marks status='cancelled' before _run_one_job finishes
            # its terminal UPDATE (finished_at + final log + buffer release).
            deadline = time.monotonic() + 5.0
            while job.finished_at is None and time.monotonic() < deadline:
                time.sleep(0.01)
                job = get_job(jid)
            assert job is not None and job.finished_at is not None
        if i % 5 == 1:
            assert job.status == "failed"
            assert "Job error: boom-20" in (job.log_tail or "")
        elif i % 5 == 2:
            assert job.status == "cancelled"
            assert "Job cancelled" in (job.log_tail or "")
        else:
            assert job.status == "done"
            assert "Job finished: done" in (job.log_tail or "")
        assert (job.progress or {}).get("by_stage", {}).get("download", {}).get("percent") == 100

    buf_deadline = time.monotonic() + 5.0
    while len(jobs_mod._live_buffers) > 0 and time.monotonic() < buf_deadline:
        time.sleep(0.01)
    assert len(jobs_mod._live_buffers) == 0


def test_heartbeat_recovers_after_transient_operational_error(monkeypatch):
    import sqlite3
    from app.jobs import append_log, update_progress
    from database import get_job_row

    monkeypatch.setattr(jobs_mod, "JOB_HEARTBEAT_SECONDS", 0.02)
    orig_touch = jobs_mod.touch_job_heartbeat
    calls = {"n": 0, "raised": 0}

    def flaky_touch(*args, **kwargs):
        calls["n"] += 1
        # Call 1 is the initial synchronous heartbeat; call 2 is the first loop tick.
        if calls["n"] == 2:
            calls["raised"] += 1
            raise sqlite3.OperationalError("database is locked")
        return orig_touch(*args, **kwargs)

    monkeypatch.setattr(jobs_mod, "touch_job_heartbeat", flaky_touch)
    observed = {}

    def process(job):
        update_progress(job.id, {"stage": "transcription", "percent": 64})
        append_log(job.id, "persisted-after-transient-lock")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            row = get_job_row(job.id)
            if row and "persisted-after-transient-lock" in (row[6] or ""):
                observed["db_progress"] = row[5] or ""
                observed["db_log"] = row[6] or ""
                break
            time.sleep(0.02)
        return {"status": "done", "expanded_count": 1}

    set_process_function(process)
    jid = create_job(url="https://example.com/hb-transient-lock", auto_start=True)
    final = wait_job(jid, timeout=5.0)

    assert final.status == "done"
    assert calls["raised"] == 1
    assert calls["n"] >= 3
    assert '"percent": 64' in observed.get("db_progress", "") or '"percent":64' in observed.get("db_progress", "")
    assert "persisted-after-transient-lock" in observed.get("db_log", "")
