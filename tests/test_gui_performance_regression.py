"""Cross-layer regressions. No wall-clock thresholds or external programs."""

from types import SimpleNamespace
import threading

import pytest

import database
from app import jobs
from config import Config
from core.worker import TranscriberWorker
from utils.backup import backup_database


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = Config()
    monkeypatch.setattr(cfg, "data_dir", tmp_path)
    monkeypatch.setattr(cfg, "db_path", tmp_path / "isolated.db")
    database.init_database()
    monkeypatch.setattr(jobs, "_process_fn", None)
    monkeypatch.setattr(jobs, "_active_worker", None)
    # Keep the initial and terminal flushes. Drive the intervening heartbeat
    # explicitly, so the test never races the ten-second scheduler.
    class ManualHeartbeat:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

        def join(self, **kwargs):
            pass

    monkeypatch.setattr(
        jobs, "threading", SimpleNamespace(Thread=ManualHeartbeat, Event=threading.Event)
    )
    return cfg.db_path


@pytest.mark.parametrize("outcome", ["done", "failed", "cancelled"])
def test_worker_burst_survives_rollover_stale_read_and_final_flush(store, monkeypatch, outcome):
    jid = jobs.create_job(path="sample.wav", auto_start=False)
    reader = jobs.JobLogReader()
    local = []
    statements = []
    connect = database._connect

    def trace():
        conn = connect()
        conn.set_trace_callback(lambda sql: statements.append(sql.split()[0].upper()))
        return conn

    monkeypatch.setattr(database, "_connect", trace)
    line = "á 🔉" * 50

    def produce(worker, items):
        # Through the default bridge, preserving its real progress/log callbacks.
        reader.read(jobs.get_job(jid))
        statements.clear()
        received = []
        for index in range(100):
            worker._update_progress({"stage": "transcription", "percent": index})
            worker.log(line)
            delta = reader.read(jobs.get_job(jid))
            received.extend(delta.lines)
        local.append((received, set(statements)))
        statements.clear()
        progress, tail, pos = jobs._snapshot_live_buffer(jid, include_position=True)
        database.touch_job_heartbeat(
            jid, jobs._current_worker_id(), progress_json=progress,
            log_tail=tail, log_position=pos,
        )
        local.append(list(statements))
        older = jobs.get_job(jid)
        worker.log("fim da amostra")
        local.extend([older, reader.read(jobs.get_job(jid))])
        if outcome == "failed":
            raise RuntimeError("producer failure")
        if outcome == "cancelled":
            jobs.cancel_job(jid)
        else:
            worker._update_progress({"stage": "transcription", "percent": 100})
        return {"success": 1}

    monkeypatch.setattr(TranscriberWorker, "processar_lista", produce)
    jobs._run_one_job(jid)
    final = jobs.get_job(jid)
    assert final.status == outcome, final.error_message
    assert final.finished_at is not None
    assert jid not in jobs._live_buffers
    assert local[0][0] == [line] * 100
    assert local[0][1] == {"PRAGMA", "SELECT"}
    assert local[1].count("UPDATE") == local[1].count("COMMIT") == 1
    assert local[2].log_position > 12000 >= len(local[2].log_tail)
    assert local[2].progress["last"]["percent"] == 99
    assert local[3] == jobs.LogDelta(("fim da amostra",))
    assert reader.read(local[2]).stale
    terminal = {
        "done": "Job finished: done",
        "cancelled": "Job cancelled",
        "failed": "Job error: producer failure",
    }
    assert reader.read(final) == jobs.LogDelta((terminal[outcome],))
    assert reader.read(final) == jobs.LogDelta(())
    assert final.progress["by_stage"]["transcription"]["percent"] == (
        100 if outcome == "done" else 99
    )
    assert jobs.JobLogReader().read(final).lost
    assert "log_position" not in final.to_dict()


def test_twenty_jobs_release_buffers_and_switch_log_identity(store, monkeypatch):
    reader = jobs.JobLogReader()

    def produce(worker, items):
        worker._update_progress({"stage": "download", "percent": 100})
        worker.log("mesma linha")
        return {"success": 1}

    monkeypatch.setattr(TranscriberWorker, "processar_lista", produce)
    for i in range(20):
        jid = jobs.create_job(path=f"{i}.wav", auto_start=False)
        jobs._run_one_job(jid)
        job = jobs.get_job(jid)
        assert job.status == "done"
        assert job.progress["last"]["percent"] == 100
        assert reader.read(job).lines == (
            "Job started (local)", "mesma linha", "Job finished: done",
        )
        assert jid not in jobs._live_buffers
        assert jid not in jobs._job_hooks


def test_restore_preserves_snapshot_and_blocks_queued_work(store, tmp_path):
    database.set_settings_bulk({"whisper_threads": "2", "whisper_use_gpu": "1"})
    jid = jobs.create_job(path="before.wav", auto_start=False)
    jobs.cancel_job(jid)
    backup = backup_database(tmp_path / "copies")
    database.set_settings_bulk({"whisper_threads": "4", "whisper_use_gpu": "0"})
    pending = jobs.create_job(path="after.wav", auto_start=False)
    with pytest.raises(database.ActiveWorkError):
        database.restore_database_guarded(backup)
    assert jobs.get_job(pending).status == "queued"
    assert database.get_setting("whisper_threads") == "4"
    jobs.cancel_job(pending)
    database.restore_database_guarded(backup)
    assert jobs.get_job(pending) is None
    assert jobs.get_job(jid).status == "cancelled"
    assert database.get_setting("whisper_threads") == "2"
    assert database.get_setting("whisper_use_gpu") == "1"


def test_same_size_tail_advances_for_two_independent_readers(store):
    jid = jobs.create_job(path="audio.wav", auto_start=False)
    line = "ç" * 119
    jobs.append_log(jid, "\n".join([line] * 100))
    first = jobs.get_job(jid)
    assert len(first.log_tail) == jobs.LOG_TAIL_MAX_CHARS
    readers = jobs.JobLogReader(), jobs.JobLogReader()
    for reader in readers:
        assert reader.read(first) == jobs.LogDelta((line,) * 100)

    jobs.append_log(jid, line)
    second = jobs.get_job(jid)
    assert second.log_tail == first.log_tail
    assert second.log_position == first.log_position + len(line) + 1
    for reader in readers:
        assert reader.read(second) == jobs.LogDelta((line,))
        assert reader.read(first).stale
        assert reader.read(second) == jobs.LogDelta(())
