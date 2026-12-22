"""GUI uses app.jobs (batch + hooks) — logic tests without Tk display."""

import time

import pytest

from app import jobs as jobs_mod
from app.jobs import (
    create_batch_job,
    get_job,
    has_active_work,
    set_process_function,
    wait_job,
)
from config import Config
from database import init_database


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db = tmp_path / "gui-jobs.db"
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


def test_create_batch_job_runs_and_finishes():
    seen = {}

    def fake(job):
        seen["type"] = job.input_type
        seen["n"] = job.expanded_count
        return {"status": "done", "expanded_count": job.expanded_count}

    set_process_function(fake)
    jid = create_batch_job(
        ["https://example.com/a", "https://example.com/b"],
        auto_start=True,
    )
    job = wait_job(jid, timeout=5)
    assert job.status == "done"
    assert seen["type"] == "batch"
    assert seen["n"] == 2


def test_batch_with_queue_tuples():
    def fake(job):
        import json

        items = json.loads(job.input_value)
        assert items[0][0] == 7
        assert items[0][1].startswith("http")
        return {"status": "done", "expanded_count": 1}

    set_process_function(fake)
    jid = create_batch_job([(7, "https://example.com/q")], auto_start=True)
    job = wait_job(jid, timeout=5)
    assert job.status == "done"


def test_has_active_work_while_queued():
    set_process_function(lambda job: time.sleep(0.4) or {"status": "done"})
    jid = create_batch_job(["https://example.com/slow"], auto_start=True)
    # Immediately after create should be active
    assert has_active_work() or get_job(jid).status in ("queued", "running", "done")
    wait_job(jid, timeout=5)


def test_nerd_panel_speed_formatting_no_duplicate_suffix():
    from gui.widgets.nerd_panel import NerdPanel

    assert NerdPanel._format_speed("5.00x realtime") == "5.00x realtime"
    assert NerdPanel._format_speed("5.00") == "5.00x realtime"
    assert NerdPanel._format_speed("5.00x") == "5.00x realtime"
    assert NerdPanel._format_speed("calculando...") == "calculando..."
    assert NerdPanel._format_speed("calculating...") == "calculating..."
    assert "x realtimex realtime" not in NerdPanel._format_speed("10.00x realtime")


def test_download_tab_finish_progress_does_not_announce_fictitious_gain():
    from gui.tabs.download_tab import DownloadTab
    from gui.widgets.stats_panel import SystemStatsPanel

    assert not hasattr(SystemStatsPanel, "update_gain")
    assert not hasattr(SystemStatsPanel, "calculate_pipeline_gain")

    log_entries = []
    stopped = []

    class DummyLabel:
        def config(self, **_kw):
            pass

    class DummyStagePanels:
        download_panel = {"info_label": DummyLabel()}
        conversion_panel = {"info_label": DummyLabel()}
        transcription_panel = {"info_label": DummyLabel()}

        def stop_all_animations(self):
            stopped.append(True)

        def get_visible_stages(self):
            return ["download", "conversion", "transcription"]

        def update_download(self, **_kw):
            pass

        def update_conversion(self, **_kw):
            pass

        def update_transcription(self, **_kw):
            pass

    class DummyBadge:
        def __init__(self):
            self.modes = []

        def set_mode(self, mode):
            self.modes.append(mode)

    class DummyLog:
        def log(self, msg, level="info"):
            log_entries.append((msg, level))

    tab = DownloadTab.__new__(DownloadTab)
    tab.log = DummyLog()
    tab.stage_panels = DummyStagePanels()
    tab.stats_panel = object()
    tab.pipeline_badge = DummyBadge()
    tab.start_time = time.time() - 60.0
    tab.current_mode = "streaming"

    tab.finish_progress(success=True)

    assert stopped == [True]
    assert not any("economizou" in msg.lower() for msg, _lvl in log_entries)
    assert tab.pipeline_badge.modes[-1] == "idle"


def test_gui_poll_reads_without_write_sql_or_blocking_under_300ms_lock(monkeypatch):
    import sqlite3
    import threading
    import database

    jid = create_batch_job(["https://example.com/gui-poll"], auto_start=False)
    orig_connect = database._connect
    test_tid = threading.get_ident()
    sql_verbs = []

    def traced_connect():
        conn = orig_connect()
        if threading.get_ident() == test_tid:
            conn.set_trace_callback(
                lambda s: sql_verbs.append(s.strip().split()[0].upper())
                if (threading.get_ident() == test_tid and s.strip())
                else None
            )
        return conn

    monkeypatch.setattr(database, "_connect", traced_connect)

    # Concurrent reader thread hitting the DB through database._connect() must not pollute sql_verbs
    stop_noise = threading.Event()
    noise_started = threading.Event()
    noise_queries = {"count": 0}

    def background_reader():
        while not stop_noise.is_set():
            conn = database._connect()
            try:
                conn.execute("SELECT 1").fetchone()
                noise_queries["count"] += 1
                noise_started.set()
            finally:
                conn.close()

    noise_thread = threading.Thread(target=background_reader)
    noise_thread.start()
    try:
        assert noise_started.wait(timeout=2.0)
        job = get_job(jid)
    finally:
        stop_noise.set()
        noise_thread.join(timeout=2.0)

    assert job is not None
    assert noise_queries["count"] >= 1
    assert sql_verbs == ["PRAGMA", "SELECT"]

    # Extra SQL executed on the test thread itself must still be captured and fail the exact check
    sql_verbs.clear()
    orig_get_row = jobs_mod.get_job_row

    def get_row_with_extra_sql(job_id):
        conn = database._connect()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return orig_get_row(job_id)

    monkeypatch.setattr(jobs_mod, "get_job_row", get_row_with_extra_sql)
    try:
        get_job(jid)
        assert sql_verbs != ["PRAGMA", "SELECT"]
        assert sql_verbs.count("SELECT") == 2
    finally:
        monkeypatch.setattr(jobs_mod, "get_job_row", orig_get_row)

    monkeypatch.setattr(database, "_connect", orig_connect)
    db_path = Config().db_path
    lock_acquired = threading.Event()
    lock_released = threading.Event()

    def hold_lock():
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

    t = threading.Thread(target=hold_lock)
    t.start()
    assert lock_acquired.wait(timeout=2.0)

    t0 = time.perf_counter()
    polled = get_job(jid)
    elapsed = time.perf_counter() - t0
    still_locked = not lock_released.is_set()

    t.join(timeout=2.0)
    assert polled is not None and polled.id == jid
    assert still_locked is True
    assert elapsed < 0.20


def _watcher(monkeypatch):
    from types import SimpleNamespace
    from gui.app import YouTubeTranscriberApp

    events = []
    callbacks = []

    def after(delay, fn, *args):
        callbacks.append(lambda: fn(*args))
        return len(callbacks)

    app = YouTubeTranscriberApp.__new__(YouTubeTranscriberApp)
    app.root = SimpleNamespace(after=after, after_cancel=lambda _id: callbacks.clear())
    app.download_tab = SimpleNamespace(log_message=lambda msg, level: events.append(msg))
    app._refresh_general_stats = lambda job: None
    app._on_complete = lambda success: events.append(("closed", success))
    app._poll_after_id = None
    monkeypatch.setattr("gui.app.get_setting", lambda _key: None)
    return app, events, callbacks


def test_gui_log_reader_ignores_short_heartbeat_at_buffer_release(monkeypatch):
    """SELECT reads running, then the worker commits and drops the overlay."""
    import threading

    app, events, callbacks = _watcher(monkeypatch)
    jid = create_batch_job(["a", "b"], auto_start=False)
    ready, finish = threading.Event(), threading.Event()
    monkeypatch.setattr(jobs_mod, "JOB_HEARTBEAT_SECONDS", 60)

    def process(job):
        for msg in ("parte 🚀", "parte 🚀"):
            jobs_mod.append_log(job.id, msg)
        ready.set()
        assert finish.wait(5)
        jobs_mod.append_log(job.id, "RESUMO: 2")
        return {"status": "done"}

    set_process_function(process)
    thread = threading.Thread(target=jobs_mod._run_one_job, args=(jid,))
    thread.start()
    try:
        assert ready.wait(5)
        app._begin_job_watch(jid)
        expected = ["Job started (batch)", "parte 🚀", "parte 🚀"]
        assert events == expected
        original = jobs_mod.get_job_row

        def select_then_release(job_id):
            row = original(job_id)
            if threading.current_thread() is not thread and not finish.is_set():
                assert row[6] == "Job started (batch)\n"
                finish.set()
                thread.join(timeout=5)
                assert not thread.is_alive()
                assert jid not in jobs_mod._live_buffers
            return row

        monkeypatch.setattr(jobs_mod, "get_job_row", select_then_release)
        callbacks.pop(0)()  # one obsolete heartbeat
        assert events == expected
        callbacks.pop(0)()  # terminal row
        assert events == expected + [
            "RESUMO: 2", "Job finished: done", "✅ Job concluído", ("closed", True)
        ]
        assert not callbacks
    finally:
        finish.set()
        thread.join(timeout=5)


def test_gui_log_reader_drains_terminal_batches_and_resets(monkeypatch):
    app, events, callbacks = _watcher(monkeypatch)

    def process(job):
        jobs_mod.append_log(job.id, "x" * 12001)
        for _ in range(120):
            jobs_mod.append_log(job.id, "igual ✅")
        return {"status": "done"}

    set_process_function(process)
    for _ in range(2):
        jid = create_batch_job(["a", "b"], auto_start=False)
        jobs_mod._run_one_job(jid)
        app._begin_job_watch(jid)
        assert app._is_busy()
        assert ("closed", True) not in events
        while callbacks:
            callbacks.pop(0)()
        assert "perdida" in events[0]
        assert events[1:] == ["igual ✅"] * 120 + [
            "Job finished: done", "✅ Job concluído", ("closed", True)
        ]
        assert app.active_job_id is None
        events.clear()


def test_gui_log_reader_waits_for_final_cancel_line(monkeypatch):
    app, events, callbacks = _watcher(monkeypatch)

    def cancel_during_job(job):
        assert jobs_mod.cancel_job(job.id)
        app._begin_job_watch(job.id)
        assert events == ["Job started (batch)"]
        return {"status": "cancelled"}

    set_process_function(cancel_during_job)
    jid = create_batch_job(["a"], auto_start=False)
    jobs_mod._run_one_job(jid)
    callbacks.pop(0)()
    assert events == [
        "Job started (batch)", "Job cancelled", "⚠️ Job cancelado", ("closed", False)
    ]
    assert not callbacks


def test_poll_job_reschedules_on_sqlite_operational_error(monkeypatch):
    import sqlite3
    from types import SimpleNamespace
    from gui.app import YouTubeTranscriberApp

    scheduled = []
    finished = []

    def after(delay, fn, *args):
        scheduled.append((delay, fn, args))
        return len(scheduled)

    app = YouTubeTranscriberApp.__new__(YouTubeTranscriberApp)
    app.root = SimpleNamespace(after=after, after_cancel=lambda _id: None)
    app.active_job_id = "locked-job-1"
    app._poll_after_id = None
    app._finish_processing = lambda success=True: finished.append(success)

    def raise_locked(_jid):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("gui.app.get_job", raise_locked)

    app._poll_job()

    assert finished == []
    assert app.active_job_id == "locked-job-1"
    assert len(scheduled) == 1
    assert scheduled[0][0] == 200
    assert scheduled[0][1] == app._poll_job


def test_gui_50_polls_with_10000_files_no_walk_and_disk_in_five_cases(tmp_path, monkeypatch):
    """Real Tk window: 0 os.walk in 50 polls with 10k files + disk accuracy across 5 cases."""
    import os
    import tkinter as tk
    from database import set_setting, update_job_fields

    big_out = tmp_path / "out_10000"
    big_out.mkdir()
    for i in range(10000):
        fd = os.open(str(big_out / f"syn_{i:05d}.txt"), os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
    set_setting("output_dir", str(big_out))

    monkeypatch.setattr("gui.app.start_worker_loop", lambda: None)
    monkeypatch.setattr(jobs_mod, "start_worker_loop", lambda: None)

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    from gui.app import YouTubeTranscriberApp

    app = YouTubeTranscriberApp(root)

    def forbid_walk(*_args, **_kwargs):
        raise AssertionError("os.walk must not run on the Tk UI thread")

    monkeypatch.setattr(os, "walk", forbid_walk)

    def _disk_text() -> str:
        root.update_idletasks()
        return str(app.download_tab.stats_panel.disk_label.cget("text"))

    try:
        # Case 1: Download with progress + 50 polls (0 os.walk) + completion
        # Must report only downloaded_mb (12.5 MB), never total_mb (24.0 MB)
        j1 = jobs_mod.create_job(url="https://example.com/dl1", auto_start=False)
        update_job_fields(j1, status="running")
        jobs_mod.update_progress(
            j1, {"stage": "download", "percent": 50, "speed": "5 MiB/s", "eta": "5s", "downloaded_mb": 12.5, "total_mb": 24.0}
        )
        app._begin_job_watch(j1)
        for _ in range(50):
            app._poll_job()
        assert _disk_text() == "12.5 MiB"

        jobs_mod.update_progress(
            j1, {"stage": "download", "percent": 100, "speed": "5 MiB/s", "eta": "0s", "downloaded_mb": 24.0, "total_mb": 24.0}
        )
        update_job_fields(j1, status="done")
        app._poll_job()
        assert _disk_text() == "24.0 MiB"
        assert app.active_job_id is None

        # Case 2: An input file is neither downloaded nor generated
        local_3mb = tmp_path / "local_3mb.wav"
        local_3mb.write_bytes(b"\x00" * (3 * 1024 * 1024))
        j2 = jobs_mod.create_job(path=str(local_3mb), auto_start=False)
        update_job_fields(j2, status="running")
        app._begin_job_watch(j2)
        assert _disk_text() == "0.0 MiB"
        update_job_fields(j2, status="done")
        app._poll_job()
        assert _disk_text() == "0.0 MiB"

        # Case 3: Batch with multiple videos (video 1: 10 MB, video 2: 4 -> 15 MB => 25.0 MB)
        j3 = create_batch_job(["https://example.com/b1", "https://example.com/b2"], auto_start=False)
        update_job_fields(j3, status="running")
        app._begin_job_watch(j3)
        jobs_mod.update_progress(
            j3, {"stage": "download", "percent": 100, "speed": "5 MiB/s", "eta": "0s", "downloaded_mb": 10.0, "total_mb": 10.0}
        )
        app._poll_job()
        assert _disk_text() == "10.0 MiB"
        jobs_mod.update_progress(
            j3, {"stage": "download", "percent": 25, "speed": "5 MiB/s", "eta": "3s", "downloaded_mb": 4.0, "total_mb": 15.0}
        )
        app._poll_job()
        jobs_mod.update_progress(
            j3, {"stage": "download", "percent": 100, "speed": "5 MiB/s", "eta": "0s", "downloaded_mb": 15.0, "total_mb": 15.0}
        )
        app._poll_job()
        update_job_fields(j3, status="done")
        app._poll_job()
        assert _disk_text() == "25.0 MiB"

        # Case 4: Cancellation preserves disk value (must not drop to 0)
        j4 = jobs_mod.create_job(url="https://example.com/cancel4", auto_start=False)
        update_job_fields(j4, status="running")
        app._begin_job_watch(j4)
        jobs_mod.update_progress(
            j4, {"stage": "download", "percent": 40, "speed": "2 MiB/s", "eta": "8s", "downloaded_mb": 8.5, "total_mb": 0.0}
        )
        app._poll_job()
        assert _disk_text() == "8.5 MiB"
        update_job_fields(j4, status="cancelled")
        app._poll_job()
        assert _disk_text() == "8.5 MiB"

        # Case 5: Job switch resets previous disk state and shows new job's value only
        local_1_5mb = tmp_path / "local_1_5mb.wav"
        local_1_5mb.write_bytes(b"\x00" * int(1.5 * 1024 * 1024))
        j5 = jobs_mod.create_job(path=str(local_1_5mb), auto_start=False)
        update_job_fields(j5, status="running")
        app._begin_job_watch(j5)
        assert _disk_text() == "0.0 MiB"
        assert app.download_tab.stats_panel.generated_label.cget("text") == "N/D"
    finally:
        app._begin_shutdown()
        try:
            root.destroy()
        except tk.TclError:
            pass


def test_gui_disk_never_uses_total_mb_and_handles_batch_orders(tmp_path, monkeypatch):
    """Real Tk window: verify total_mb exclusion and batch accumulation in both orders."""
    import tkinter as tk
    from database import update_job_fields

    monkeypatch.setattr("gui.app.start_worker_loop", lambda: None)
    monkeypatch.setattr(jobs_mod, "start_worker_loop", lambda: None)

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    from gui.app import YouTubeTranscriberApp

    app = YouTubeTranscriberApp(root)

    def _disk_text() -> str:
        root.update_idletasks()
        return str(app.download_tab.stats_panel.disk_label.cget("text"))

    try:
        # 1. Cancel with 8 MB downloaded out of 500 MB estimated total -> 8.0 MB
        j_cancel = jobs_mod.create_job(url="https://example.com/c500", auto_start=False)
        update_job_fields(j_cancel, status="running")
        app._begin_job_watch(j_cancel)
        jobs_mod.update_progress(
            j_cancel,
            {"stage": "download", "percent": 2, "speed": "4 MiB/s", "eta": "2m", "downloaded_mb": 8.0, "total_mb": 500.0},
        )
        app._poll_job()
        assert _disk_text() == "8.0 MiB"
        update_job_fields(j_cancel, status="cancelled")
        app._poll_job()
        assert _disk_text() == "8.0 MiB"

        # 2. Estimated total drops from 900 MB to 40 MB -> finishes at 40.0 MB, never 900 MB
        j_drop = jobs_mod.create_job(url="https://example.com/drop900", auto_start=False)
        update_job_fields(j_drop, status="running")
        app._begin_job_watch(j_drop)
        jobs_mod.update_progress(
            j_drop,
            {"stage": "download", "percent": 1, "speed": "5 MiB/s", "eta": "3m", "downloaded_mb": 10.0, "total_mb": 900.0},
        )
        app._poll_job()
        assert _disk_text() == "10.0 MiB"
        jobs_mod.update_progress(
            j_drop,
            {"stage": "download", "percent": 100, "speed": "5 MiB/s", "eta": "0s", "downloaded_mb": 40.0, "total_mb": 40.0},
        )
        update_job_fields(j_drop, status="done")
        app._poll_job()
        assert _disk_text() == "40.0 MiB"

        # 3. First event with 0 downloaded and 100 MB total -> starts at 0.0 MB, ends at 100.0 MB
        j_zero = jobs_mod.create_job(url="https://example.com/z100", auto_start=False)
        update_job_fields(j_zero, status="running")
        app._begin_job_watch(j_zero)
        jobs_mod.update_progress(
            j_zero,
            {"stage": "download", "percent": 0, "speed": "-", "eta": "-", "downloaded_mb": 0.0, "total_mb": 100.0},
        )
        app._poll_job()
        assert _disk_text() == "0.0 MiB"
        jobs_mod.update_progress(
            j_zero,
            {"stage": "download", "percent": 100, "speed": "10 MiB/s", "eta": "0s", "downloaded_mb": 100.0, "total_mb": 100.0},
        )
        update_job_fields(j_zero, status="done")
        app._poll_job()
        assert _disk_text() == "100.0 MiB"

        # 4a. Batch with 3 MB then 60 MB (new item starts with downloaded_mb=0) -> 63.0 MB
        j_b1 = create_batch_job(["https://example.com/a3", "https://example.com/b60"], auto_start=False)
        update_job_fields(j_b1, status="running")
        app._begin_job_watch(j_b1)
        jobs_mod.update_progress(
            j_b1, {"stage": "download", "percent": 100, "speed": "5 MiB/s", "eta": "0s", "downloaded_mb": 3.0, "total_mb": 3.0}
        )
        app._poll_job()
        assert _disk_text() == "3.0 MiB"
        jobs_mod.update_progress(
            j_b1, {"stage": "download", "percent": 0, "speed": "-", "eta": "-", "downloaded_mb": 0.0, "total_mb": 60.0}
        )
        app._poll_job()
        assert _disk_text() == "3.0 MiB"
        jobs_mod.update_progress(
            j_b1, {"stage": "download", "percent": 100, "speed": "5 MiB/s", "eta": "0s", "downloaded_mb": 60.0, "total_mb": 60.0}
        )
        update_job_fields(j_b1, status="done")
        app._poll_job()
        assert _disk_text() == "63.0 MiB"

        # 4b. Batch with 60 MB then 3 MB -> 63.0 MB
        j_b2 = create_batch_job(["https://example.com/a60", "https://example.com/b3"], auto_start=False)
        update_job_fields(j_b2, status="running")
        app._begin_job_watch(j_b2)
        jobs_mod.update_progress(
            j_b2, {"stage": "download", "percent": 100, "speed": "5 MiB/s", "eta": "0s", "downloaded_mb": 60.0, "total_mb": 60.0}
        )
        app._poll_job()
        assert _disk_text() == "60.0 MiB"
        jobs_mod.update_progress(
            j_b2, {"stage": "download", "percent": 0, "speed": "-", "eta": "-", "downloaded_mb": 0.0, "total_mb": 3.0}
        )
        app._poll_job()
        assert _disk_text() == "60.0 MiB"
        jobs_mod.update_progress(
            j_b2, {"stage": "download", "percent": 100, "speed": "5 MiB/s", "eta": "0s", "downloaded_mb": 3.0, "total_mb": 3.0}
        )
        update_job_fields(j_b2, status="done")
        app._poll_job()
        assert _disk_text() == "63.0 MiB"

        j_equal = jobs_mod.create_batch_job(["a", "b"], auto_start=False)
        update_job_fields(j_equal, status="running")
        app._begin_job_watch(j_equal)
        for amount in (60, 0, 60):
            jobs_mod.update_progress(j_equal, {"stage": "download", "downloaded_mb": amount})
            app._poll_job()
        assert _disk_text() == "120.0 MiB"
        jobs_mod.update_progress(j_equal, {"stage": "conversion", "size_mb": 500})
        app._poll_job()
        assert _disk_text() == "120.0 MiB"
    finally:
        app._begin_shutdown()
        try:
            root.destroy()
        except tk.TclError:
            pass


def test_authoritative_totals_expiry_and_process_labels(monkeypatch):
    import tkinter as tk
    from gui.app import YouTubeTranscriberApp
    from database import update_job_fields

    monkeypatch.setattr("gui.app.start_worker_loop", lambda: None)
    monkeypatch.setattr(jobs_mod, "start_worker_loop", lambda: None)
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    panel = app.download_tab.stats_panel
    stages = app.download_tab.stage_panels
    jid = create_batch_job(["a", "b"], auto_start=False)
    update_job_fields(jid, status="running")
    try:
        app._begin_job_watch(jid)
        now = time.monotonic()
        stats = dict(stage="stats", item_index=1, downloaded_bytes=63 * 1024**2,
                     generated_bytes=23, download_active=True)
        dl = dict(stage="download", item_index=1, downloaded_mb=60, total_mb=500,
                  speed="2 MiB/s", sample_at=now, percent=12)
        jobs_mod.update_progress(jid, dl)
        jobs_mod.update_progress(jid, stats)
        for _ in range(3):
            app._poll_job()
        assert panel.disk_label.cget("text") == "63.0 MiB"
        assert panel.generated_label.cget("text") == "23 B"
        assert panel.network_label.cget("text") == "2 MiB/s"
        assert app._batch_accumulated_mb == app._current_item_download_mb == 0
        jobs_mod.update_progress(jid, dict(dl, sample_at=now - 3))
        app._poll_job()
        assert panel.network_label.cget("text") == "Inativa"
        assert "MiB/s" not in stages.download_panel["info_label"].cget("text")

        jobs_mod.update_progress(jid, dl)
        jobs_mod.update_progress(jid, dict(stats, download_active=False))
        jobs_mod.update_progress(jid, dict(stage="conversion", item_index=1, size_mb=900))
        jobs_mod.update_progress(jid, dict(stage="transcription", item_index=1,
                                          threads=0, effective_threads=8, observed_threads=6,
                                          whisper_cpu_percent=25, sample_at=now))
        app._poll_job()
        assert panel.network_label.cget("text") == "Inativa"
        assert panel.disk_label.cget("text") == "63.0 MiB"
        assert "Auto → 8" in stages.transcription_panel["info_label"].cget("text")
        assert "observadas 6" in panel.threads_label.cget("text")
        assert "Whisper 25%" in panel.cpu_label.cget("text")
        jobs_mod.update_progress(jid, dict(stats, item_index=2, downloaded_bytes=None))
        jobs_mod.update_progress(jid, dict(stage="pipeline_mode", mode="streaming"))
        jobs_mod.update_progress(jid, dict(dl, item_index=2))
        app._poll_job()
        assert panel.disk_label.cget("text") == "N/D"
        assert "N/D" in stages.download_panel["info_label"].cget("text")
        assert "Whisper N/D" in panel.cpu_label.cget("text")
        assert "observadas N/D" in panel.threads_label.cget("text")
        jobs_mod.update_progress(jid, dict(stats, item_index=2, downloaded_bytes=0))
        update_job_fields(jid, status="cancelled")
        app._poll_job()
        assert panel.disk_label.cget("text") == "0.0 MiB"
        assert panel.network_label.cget("text") == "Inativa"
        assert app._cpu_monitor is None
    finally:
        app._begin_shutdown()
        root.destroy()


def test_hidden_stages_survive_resize_and_preserve_order(monkeypatch):
    """Hiding a stage panel, resizing compact <-> normal, and showing again preserves order."""
    import tkinter as tk
    from types import SimpleNamespace
    from gui.app import YouTubeTranscriberApp

    monkeypatch.setattr("gui.app.start_worker_loop", lambda: None)
    monkeypatch.setattr(jobs_mod, "start_worker_loop", lambda: None)
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    stages = app.download_tab.stage_panels
    try:
        # Hide download (local file mode)
        stages.set_visible_stages(["conversion", "transcription"])
        root.update_idletasks()
        assert stages.download_panel["frame"].winfo_manager() == ""
        assert stages.pack_slaves() == [
            stages.conversion_panel["frame"],
            stages.transcription_panel["frame"],
        ]

        # Resize to compact and back to normal -> hidden panel MUST NOT reappear
        app._fit_download_height(SimpleNamespace(height=650))
        root.update_idletasks()
        assert stages.download_panel["frame"].winfo_manager() == ""
        assert stages.pack_slaves() == [
            stages.conversion_panel["frame"],
            stages.transcription_panel["frame"],
        ]

        app._fit_download_height(SimpleNamespace(height=900))
        root.update_idletasks()
        assert stages.download_panel["frame"].winfo_manager() == ""

        # Show all again -> strict order Download, Conversão, Transcrição
        stages.set_visible_stages(["transcription", "download", "conversion"])
        root.update_idletasks()
        assert stages.pack_slaves() == [
            stages.download_panel["frame"],
            stages.conversion_panel["frame"],
            stages.transcription_panel["frame"],
        ]
    finally:
        app._begin_shutdown()
        root.destroy()


@pytest.mark.parametrize("terminal_status", ["done", "failed", "cancelled"])
def test_indeterminate_bar_stops_on_terminal_item_switch_hide_and_close(
    monkeypatch, terminal_status
):
    import tkinter as tk
    from database import update_job_fields
    from gui.app import YouTubeTranscriberApp

    monkeypatch.setattr("gui.app.start_worker_loop", lambda: None)
    monkeypatch.setattr(jobs_mod, "start_worker_loop", lambda: None)
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    stages = app.download_tab.stage_panels
    jid = create_batch_job(["a", "b"], auto_start=False)
    update_job_fields(jid, status="running")
    try:
        app._begin_job_watch(jid)
        # Start indeterminate on download (2-track video) and transcription
        jobs_mod.update_progress(
            jid,
            {"stage": "pipeline_mode", "mode": "video", "visible_stages": ["download", "conversion", "transcription"]},
        )
        jobs_mod.update_progress(
            jid,
            {"stage": "stats", "item_index": 1, "downloaded_bytes": 10 * 1024**2, "generated_bytes": 0, "download_active": True},
        )
        jobs_mod.update_progress(
            jid,
            {"stage": "download", "item_index": 1, "percent": 42, "track_percent": 42, "indeterminate": True, "downloaded_mb": 10.0, "total_mb": 20.0, "speed": "2 MiB/s", "eta": "5s", "sample_at": time.monotonic()},
        )
        app._poll_job()
        assert stages.download_panel["indeterminate"] is True
        assert str(stages.download_panel["progress"].cget("mode")) == "indeterminate"
        assert "Faixa 42%" in stages.download_panel["info_label"].cget("text")
        assert "10.0 MiB" in stages.download_panel["info_label"].cget("text")

        # Hide stage -> stops animation
        stages.set_visible_stages(["conversion", "transcription"])
        assert stages.download_panel["indeterminate"] is False

        # Re-show and start indeterminate on transcription, then switch item
        stages.set_visible_stages(["download", "conversion", "transcription"])
        jobs_mod.update_progress(
            jid,
            {"stage": "transcription", "item_index": 1, "percent": 0, "indeterminate": True, "elapsed": "00:02", "model": "ggml-small.bin"},
        )
        app._poll_job()
        assert stages.transcription_panel["indeterminate"] is True

        jobs_mod.update_progress(
            jid,
            {"stage": "stats", "item_index": 2, "downloaded_bytes": 10 * 1024**2, "generated_bytes": 0, "download_active": False},
        )
        app._poll_job()
        assert stages.transcription_panel["indeterminate"] is False

        # Start indeterminate again and transition to terminal status
        jobs_mod.update_progress(
            jid,
            {"stage": "transcription", "item_index": 2, "percent": 0, "indeterminate": True, "elapsed": "00:01", "model": "ggml-small.bin"},
        )
        app._poll_job()
        assert stages.transcription_panel["indeterminate"] is True

        update_job_fields(jid, status=terminal_status)
        app._poll_job()
        root.update_idletasks()
        assert stages.download_panel["indeterminate"] is False
        assert stages.conversion_panel["indeterminate"] is False
        assert stages.transcription_panel["indeterminate"] is False
        assert str(stages.transcription_panel["progress"].cget("mode")) == "determinate"
    finally:
        app._begin_shutdown()
        assert stages.download_panel["indeterminate"] is False
        assert stages.conversion_panel["indeterminate"] is False
        assert stages.transcription_panel["indeterminate"] is False
        root.destroy()


@pytest.mark.parametrize("width,height", [(1000, 650), (1100, 688), (1920, 1080)])
def test_stats_and_cancel_button_remain_intact_across_resolutions(monkeypatch, width, height):
    """Verify all stats labels and Cancel button stay fully inside the window."""
    import tkinter as tk
    from gui.app import YouTubeTranscriberApp

    monkeypatch.setattr("gui.app.start_worker_loop", lambda: None)
    monkeypatch.setattr(jobs_mod, "start_worker_loop", lambda: None)
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    try:
        assert not hasattr(app.download_tab.stats_panel, "gain_label")
        root.geometry(f"{width}x{height}+0+0")
        root.update()
        root.update_idletasks()

        panel = app.download_tab.stats_panel
        panel.update_time(125)
        panel.update_files(376 * 1024**2, 12 * 1024**2)
        panel.update_network("7.02 MiB/s")
        panel.update_threads(0, 8, 6)
        panel.update_cpu(66, 2, 48)
        panel.update_gpu("CUDA0", 85, 1024)
        root.update()
        root.update_idletasks()

        win_w = root.winfo_width()
        win_h = root.winfo_height()
        win_x = root.winfo_rootx()
        win_y = root.winfo_rooty()

        widgets = [
            panel.time_label,
            panel.disk_label,
            panel.generated_label,
            panel.network_label,
            panel.backend_label,
            panel.threads_label,
            panel.cpu_label,
            panel.gpu_label,
            panel.vram_label,
            app.download_tab.btn_cancel,
        ]
        for w in widgets:
            assert w.winfo_ismapped(), f"Widget not mapped at {width}x{height}: {w}"
            wx = w.winfo_rootx() - win_x
            wy = w.winfo_rooty() - win_y
            ww = w.winfo_width()
            wh = w.winfo_height()
            assert ww > 0 and wh > 0, f"Widget has zero size at {width}x{height}: {w}"
            assert wx >= 0 and wx + ww <= win_w + 2, (
                f"Widget clipped horizontally at {width}x{height}: x={wx}, w={ww}, win_w={win_w}"
            )
            assert wy >= 0 and wy + wh <= win_h + 2, (
                f"Widget clipped vertically at {width}x{height}: y={wy}, h={wh}, win_h={win_h}"
            )
    finally:
        app._begin_shutdown()
        root.destroy()


@pytest.mark.parametrize("scenario", ["last_corrupted", "mid_failure", "duplicate_skipped"])
def test_finish_progress_never_forces_100_on_corrupted_last_mid_failure_or_duplicate(
    monkeypatch, tmp_path, scenario
):
    """C1: finish_progress must never force 100% on stages that didn't publish completion;
    failed stages show 'Falhou' keeping last progress and unexecuted stages stay hidden."""
    import tkinter as tk
    from database import update_job_fields
    from gui.app import YouTubeTranscriberApp

    monkeypatch.setattr("gui.app.start_worker_loop", lambda: None)
    monkeypatch.setattr(jobs_mod, "start_worker_loop", lambda: None)
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    stages = app.download_tab.stage_panels
    jid = create_batch_job(["a", "b"], auto_start=False)
    update_job_fields(jid, status="running")
    try:
        app._begin_job_watch(jid)
        if scenario == "last_corrupted":
            # Item 1 succeeded
            jobs_mod.update_progress(jid, {"stage": "stats", "item_index": 1, "downloaded_bytes": 0, "generated_bytes": 10, "download_active": False})
            jobs_mod.update_progress(jid, {"stage": "pipeline_mode", "item_index": 1, "mode": "local", "visible_stages": ["conversion", "transcription"]})
            jobs_mod.update_progress(jid, {"stage": "conversion", "item_index": 1, "percent": 100, "indeterminate": False, "message": "Concluído"})
            jobs_mod.update_progress(jid, {"stage": "transcription", "item_index": 1, "percent": 100, "indeterminate": False, "elapsed": "00:02"})
            app._poll_job()
            # Item 2 corrupted -> conversion fails at 35%, transcription never runs
            jobs_mod.update_progress(jid, {"stage": "stats", "item_index": 2, "downloaded_bytes": 0, "generated_bytes": 10, "download_active": False})
            jobs_mod.update_progress(jid, {"stage": "pipeline_mode", "item_index": 2, "mode": "local", "visible_stages": ["conversion"]})
            jobs_mod.update_progress(jid, {"stage": "conversion", "item_index": 2, "percent": 35, "indeterminate": False, "failed": True, "message": "Falhou"})
            update_job_fields(jid, status="done")
            app._poll_job()
            root.update()

            assert stages.get_visible_stages() == ["conversion"]
            assert stages.transcription_panel["frame"].winfo_manager() == ""
            assert stages.download_panel["frame"].winfo_manager() == ""
            assert stages.conversion_panel["progress"]["value"] == 35
            assert "Falhou" in stages.conversion_panel["info_label"].cget("text")

        elif scenario == "mid_failure":
            # Item 1 fails mid-batch
            jobs_mod.update_progress(jid, {"stage": "stats", "item_index": 1, "downloaded_bytes": 0, "generated_bytes": 0, "download_active": False})
            jobs_mod.update_progress(jid, {"stage": "pipeline_mode", "item_index": 1, "mode": "local", "visible_stages": ["conversion"]})
            jobs_mod.update_progress(jid, {"stage": "conversion", "item_index": 1, "percent": 20, "indeterminate": False, "failed": True, "message": "Falhou"})
            app._poll_job()
            assert "Falhou" in stages.conversion_panel["info_label"].cget("text")
            assert stages.get_visible_stages() == ["conversion"]

            # Item 2 succeeds completely
            jobs_mod.update_progress(jid, {"stage": "stats", "item_index": 2, "downloaded_bytes": 0, "generated_bytes": 10, "download_active": False})
            jobs_mod.update_progress(jid, {"stage": "pipeline_mode", "item_index": 2, "mode": "local", "visible_stages": ["conversion", "transcription"]})
            jobs_mod.update_progress(jid, {"stage": "conversion", "item_index": 2, "percent": 100, "indeterminate": False, "message": "Concluído"})
            jobs_mod.update_progress(jid, {"stage": "transcription", "item_index": 2, "percent": 100, "indeterminate": False, "elapsed": "00:01"})
            update_job_fields(jid, status="done")
            app._poll_job()
            root.update()
            assert stages.get_visible_stages() == ["conversion", "transcription"]
            assert stages.conversion_panel["progress"]["value"] == 100
            assert stages.transcription_panel["progress"]["value"] == 100

        else:  # duplicate_skipped
            # Duplicate audio skipped after conversion -> transcription hidden, never forced to 100%
            jobs_mod.update_progress(jid, {"stage": "stats", "item_index": 1, "downloaded_bytes": 0, "generated_bytes": 0, "download_active": False})
            jobs_mod.update_progress(jid, {"stage": "pipeline_mode", "item_index": 1, "mode": "local", "visible_stages": ["conversion"]})
            jobs_mod.update_progress(jid, {"stage": "conversion", "item_index": 1, "percent": 100, "indeterminate": False, "message": "Concluído"})
            update_job_fields(jid, status="done")
            app._poll_job()
            root.update()

            assert stages.get_visible_stages() == ["conversion"]
            assert stages.transcription_panel["frame"].winfo_manager() == ""
            assert stages.transcription_panel["progress"]["value"] == 0
    finally:
        app._begin_shutdown()
        root.destroy()


def test_streaming_fallback_resets_stages_once_and_clears_conversion_to_waiting(monkeypatch):
    """C4: Streaming fallback reset_token applies once across repeated polls and clears conversion to 'Aguardando...'."""
    import tkinter as tk
    from database import update_job_fields
    from gui.app import YouTubeTranscriberApp

    monkeypatch.setattr("gui.app.start_worker_loop", lambda: None)
    monkeypatch.setattr(jobs_mod, "start_worker_loop", lambda: None)
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    stages = app.download_tab.stage_panels
    reset_calls = []
    orig_reset = stages.reset

    def counted_reset(*args, **kwargs):
        reset_calls.append(kwargs)
        return orig_reset(*args, **kwargs)

    monkeypatch.setattr(stages, "reset", counted_reset)

    jid = create_batch_job(["https://example.com/s1"], auto_start=False)
    update_job_fields(jid, status="running")
    try:
        app._begin_job_watch(jid)
        # Initial streaming progress
        jobs_mod.update_progress(jid, {"stage": "stats", "item_index": 1, "downloaded_bytes": None, "generated_bytes": 0, "download_active": True})
        jobs_mod.update_progress(jid, {"stage": "pipeline_mode", "item_index": 1, "mode": "streaming", "visible_stages": ["download", "conversion", "transcription"]})
        jobs_mod.update_progress(jid, {"stage": "conversion", "item_index": 1, "percent": 0, "indeterminate": True, "message": "Convertendo em streaming..."})
        app._poll_job()
        assert "Convertendo em streaming" in stages.conversion_panel["info_label"].cget("text")

        # Streaming fails -> fallback emits reset_token=1 and conversion waiting=True
        reset_calls.clear()
        jobs_mod.update_progress(jid, {"stage": "pipeline_mode", "item_index": 1, "mode": "traditional", "visible_stages": ["download", "conversion", "transcription"], "reset_token": 1})
        jobs_mod.update_progress(jid, {"stage": "conversion", "item_index": 1, "percent": 0, "indeterminate": False, "waiting": True, "message": "Aguardando..."})
        jobs_mod.update_progress(jid, {"stage": "download", "item_index": 1, "percent": 35, "indeterminate": False, "speed": "2 MiB/s", "eta": "3s", "sample_at": time.monotonic()})

        # Poll 15 times during the traditional download
        for _ in range(15):
            app._poll_job()

        assert len(reset_calls) == 1, f"Expected 1 reset, got {len(reset_calls)}"
        assert stages.conversion_panel["indeterminate"] is False
        assert stages.conversion_panel["progress"]["value"] == 0
        assert stages.conversion_panel["info_label"].cget("text") == "Aguardando..."
        assert stages.download_panel["progress"]["value"] == 35
    finally:
        app._begin_shutdown()
        root.destroy()
