"""Tests for app/queue.py service, batch/pause/reorder/reprocess/clear, 8-process race, and real Tk Xvfb."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import pytest

import app.jobs as jobs_mod
import app.queue as queue_mod
import database
from config import Config, DATA_DIR_ENV_VAR
from database import (
    ActiveWorkError,
    JobNotEditableError,
    add_history,
    add_video,
    get_history,
    init_database,
    restore_database_guarded,
    save_transcription,
    set_setting,
)
from utils.backup import backup_database


REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def iso_queue(tmp_path, monkeypatch):
    from utils.runtime_stats import reset_child_shutdown

    iso = tmp_path / "iso_queue"
    iso.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    Config._instance = None
    reset_child_shutdown()
    jobs_mod.stop_worker_loop(timeout=2.0)
    jobs_mod.set_process_function(None)
    init_database()
    yield tmp_path, iso
    jobs_mod.stop_worker_loop(timeout=2.0)
    jobs_mod.set_process_function(None)
    reset_child_shutdown()
    Config._instance = None


def _write_wav(path: Path, duration_sec: float = 0.5) -> Path:
    nframes = int(16000 * duration_sec)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * nframes)
    return path


def test_new_order_pause_resume_and_skip_paused_in_front(iso_queue):
    """Order and pause survive process restart; paused item in front does not block free item behind;
    active item finishes while batch is paused."""
    j1 = queue_mod.add_item("https://example.com/1", status="draft")
    j2 = queue_mod.add_item("https://example.com/2", status="draft")
    j3 = queue_mod.add_item("https://example.com/3", status="draft")

    # Reorder: move j3 to position 1
    queue_mod.reorder_items([j3, j1, j2])
    items = queue_mod.list_items(statuses=("draft",), limit=10)
    assert [i.id for i in items] == [j3, j1, j2]

    batch_id, promoted = queue_mod.process_queue(auto_start=False)
    assert promoted == [j3, j1, j2]

    # Pause j3 (at front) -> claim must skip j3 and claim j1
    assert queue_mod.pause_item(j3) is True
    assert database.get_next_queued_job_id() == j1

    # Simulate restart (clear Config singleton and re-open DB)
    Config._instance = None
    assert database.get_next_queued_job_id() == j1
    claimed1 = database.claim_next_queued_job(worker_id="w1")
    assert claimed1 == j1

    # Pause entire batch while j1 is running -> j1 finishes cleanly, j2 is NOT claimed
    assert queue_mod.pause_batch(batch_id) is True
    # Paused batch does NOT count in has_active_work once j1 finishes
    database.finalize_job(j1, target_status="done", outcome="transcribed")
    assert jobs_mod.has_active_work() is False
    assert database.claim_next_queued_job(worker_id="w1") is None
    assert database.get_next_queued_job_id() is None

    # wait_job refuses paused batch / paused item / draft immediately
    with pytest.raises(ValueError, match="pausado"):
        jobs_mod.wait_job(j2, timeout=2.0)
    d_extra = queue_mod.add_item("https://example.com/draft-only", status="draft")
    with pytest.raises(ValueError, match="draft"):
        jobs_mod.wait_job(d_extra, timeout=2.0)

    # Restore is STILL blocked by paused queued items, while draft alone does NOT block restore
    bkp = backup_database(str(iso_queue[0] / "bkp"))
    with pytest.raises(ActiveWorkError):
        restore_database_guarded(str(bkp))

    # Resume batch -> j2 is claimed, j3 still paused; resume j3 -> j3 is claimed
    assert queue_mod.resume_batch(batch_id, auto_start=False) is True
    assert database.claim_next_queued_job(worker_id="w1") == j2
    database.finalize_job(j2, target_status="done", outcome="transcribed")
    assert database.claim_next_queued_job(worker_id="w1") is None
    assert queue_mod.resume_item(j3, auto_start=False) is True
    assert database.claim_next_queued_job(worker_id="w1") == j3


def test_new_reorder_and_edit_options_reject_started_job(iso_queue):
    """Reordering and editing options check status atomically inside BEGIN IMMEDIATE."""
    j1 = queue_mod.add_item("https://example.com/e1", status="draft")
    j2 = queue_mod.add_item("https://example.com/e2", status="draft")

    updated = queue_mod.edit_options(j1, {"language": "fr", "keep_audio": True})
    assert updated["language"] == "fr"
    assert updated["keep_audio"] is True

    queue_mod.process_queue(auto_start=False)
    assert database.claim_next_queued_job(worker_id="w1") == j1

    # Now j1 is running -> reorder & edit_options MUST raise JobNotEditableError
    with pytest.raises(JobNotEditableError):
        queue_mod.reorder_item(j1, 2)
    with pytest.raises(JobNotEditableError):
        queue_mod.reorder_items([j2, j1])
    with pytest.raises(JobNotEditableError):
        queue_mod.edit_options(j1, {"language": "de"})


def test_new_failure_mid_batch_reprocess_cancel_batch_and_clear_queue(iso_queue):
    """Failure mid-batch does not stop remaining items; reprocess increments attempt & preserves history
    without duplicating worker's row; clear_queue preserves running, finished, and CLI/API standalone jobs."""
    # Standalone CLI/API job
    cli_job = jobs_mod.create_job(url="https://example.com/cli-standalone", auto_start=False)

    # Draft batch of 3 items
    ids = queue_mod.add_items(
        ["https://example.com/m1", "https://example.com/m2", "https://example.com/m3"],
        status="draft",
    )
    # Mark a legacy_queue_id on ids[1] to verify reprocess preserves it
    database.update_job_fields(ids[1], legacy_queue_id=77)
    batch_id, _ = queue_mod.process_queue(auto_start=False)

    # Claim and run manually via fake processor: m1 ok, m2 fails (recording history), m3 ok
    ran = []

    def proc(job):
        ran.append(job.id)
        if job.id == ids[1]:
            vid = add_video(job.input_value, title="m2")
            add_history(vid, "erro_transcricao", error_message="boom m2")
            return {"status": "failed", "error_message": "boom m2", "result_video_id": vid}
        return {"status": "done", "expanded_count": 1}

    jobs_mod.set_process_function(proc)
    jobs_mod.start_worker_loop()
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            states = [jobs_mod.get_job(i).status for i in ids]
            if all(s in ("done", "failed") for s in states):
                break
            time.sleep(0.05)
    finally:
        jobs_mod.stop_worker_loop(timeout=2.0)

    assert [jobs_mod.get_job(i).status for i in ids] == ["done", "failed", "done"]
    assert jobs_mod.get_job(ids[0]).outcome == "transcribed"

    # Reprocess m2: attempt 1 -> 2, legacy_queue_id preserved, history NOT duplicated
    hist_before = len(get_history(limit=50))
    next_attempt = queue_mod.reprocess_item(ids[1], auto_start=False)
    assert next_attempt == 2
    re_job = jobs_mod.get_job(ids[1])
    assert re_job.status == "queued"
    assert re_job.attempt == 2
    assert re_job.legacy_queue_id == 77
    assert re_job.error_message is None
    assert len(get_history(limit=50)) == hist_before

    # Cancel batch while m2 is running and a new item m4 is queued
    m4 = queue_mod.add_item("https://example.com/m4", status="queued", batch_id=batch_id)
    assert database.claim_specific_queued_job(ids[1], worker_id="w-cancel") is True
    cancelled_ids, running_id = queue_mod.cancel_batch(batch_id)
    assert m4 in cancelled_ids
    assert running_id == ids[1]
    assert queue_mod.get_batch(batch_id).state == "cancelled"
    assert jobs_mod.get_job(m4).status == "cancelled"
    assert jobs_mod.get_job(ids[1]).cancel_requested_at is not None

    # clear_queue removes draft + queued-in-queue + paused, NOT running, finished, or standalone CLI/API queued job
    cli_queued = jobs_mod.create_job(url="https://example.com/cli-queued-now", auto_start=False)
    d_clear = queue_mod.add_item("https://example.com/d-clear", status="draft")
    assert queue_mod.count_clearable() >= 1
    removed = queue_mod.clear_queue()
    assert removed >= 1
    assert jobs_mod.get_job(d_clear) is None
    assert jobs_mod.get_job(ids[1]) is not None  # running preserved
    assert jobs_mod.get_job(ids[0]) is not None  # finished preserved
    assert jobs_mod.get_job(cli_job) is not None  # standalone CLI/API preserved
    assert jobs_mod.get_job(cli_queued) is not None and jobs_mod.get_job(cli_queued).status == "queued"


def test_new_eight_processes_racing_batch_never_double_execute(iso_queue, tmp_path):
    """Eight real OS processes racing on a 16-item batch execute every item exactly once."""
    iso_dir = iso_queue[1]
    ids = queue_mod.add_items([f"https://example.com/race/{i}" for i in range(16)], status="draft")
    queue_mod.process_queue(auto_start=False)

    log_dir = tmp_path / "race_logs"
    log_dir.mkdir()

    worker_script = f"""
import os, sys, time
sys.path.insert(0, {str(REPO_ROOT)!r})
import database
import app.jobs as jobs_mod
from pathlib import Path

log_file = Path({str(log_dir)!r}) / f"w_{{os.getpid()}}.txt"
wid = f"proc-{{os.getpid()}}"
pid, started = database.get_process_identity()
while True:
    jid = database.claim_next_queued_job(worker_id=wid, executor_pid=pid, executor_started_at=started)
    if not jid:
        if not database.get_next_queued_job_id():
            break
        time.sleep(0.02)
        continue
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(jid + "\\n")
    time.sleep(0.01)
    database.finalize_job(jid, target_status="done", outcome="transcribed")
"""
    env = os.environ.copy()
    env[DATA_DIR_ENV_VAR] = str(iso_dir)
    procs = [
        subprocess.Popen([sys.executable, "-c", worker_script], env=env, cwd=str(REPO_ROOT))
        for _ in range(8)
    ]
    for p in procs:
        assert p.wait(timeout=30) == 0

    executed = []
    for f in log_dir.glob("w_*.txt"):
        executed.extend([l.strip() for l in f.read_text(encoding="utf-8").splitlines() if l.strip()])
    assert len(executed) == 16
    assert set(executed) == set(ids)


def test_new_real_tk_batch_of_three_cancel_reopen_and_duplicate_confirm(iso_queue, tmp_path, monkeypatch):
    """Real Tk (Xvfb): 3-item batch runs to completion across all 3 items without releasing buttons early;
    reopening with queued batch registers confirm_callback before starting worker loop and watches batch."""
    import tkinter as tk
    from gui.app import YouTubeTranscriberApp

    w1 = _write_wav(tmp_path / "tk1.wav")
    w2 = _write_wav(tmp_path / "tk2.wav")
    w3 = _write_wav(tmp_path / "tk3.wav")

    # 1. Batch of 3 items completes smoothly in real Tk
    seen = []

    def fake_proc(job):
        seen.append(job.id)
        jobs_mod.append_log(job.id, f"processed {Path(job.input_value).name}")
        time.sleep(0.05)
        return {"status": "done", "outcome": "transcribed", "expanded_count": 1}

    jobs_mod.set_process_function(fake_proc)

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    try:
        qids = queue_mod.add_items([str(w1), str(w2), str(w3)], status="draft")
        assert app.start_queue_batch(qids) is True
        deadline = time.monotonic() + 10.0
        while (app.active_job_id is not None or app.active_batch_id is not None) and time.monotonic() < deadline:
            root.update()
            time.sleep(0.02)
        assert seen == qids
        assert [jobs_mod.get_job(i).status for i in qids] == ["done", "done", "done"]
    finally:
        app._begin_shutdown()
        jobs_mod.stop_worker_loop(timeout=2.0)
        root.destroy()

    # 2. Reopen with pre-existing queued batch: confirm_callback registered BEFORE loop starts
    jobs_mod.set_process_function(None)
    dup_wav = _write_wav(tmp_path / "reopen_dup.wav")
    vid = add_video(str(dup_wav), title="reopen_dup")
    save_transcription(vid, "already exists", language="pt", model="small")

    confirm_called = []
    monkeypatch.setattr("gui.app.messagebox.askyesno", lambda t, m: (confirm_called.append(t), False)[1])

    q_reopen = queue_mod.add_item(str(dup_wav), input_type="local", status="draft")
    bid_reopen, _ = queue_mod.process_queue([q_reopen], auto_start=False)

    root2 = tk.Tk()
    app2 = YouTubeTranscriberApp(root2)
    try:
        assert app2.active_batch_id == bid_reopen
        deadline = time.monotonic() + 8.0
        while (app2.active_job_id is not None or app2.active_batch_id is not None) and time.monotonic() < deadline:
            root2.update()
            time.sleep(0.02)
        final = jobs_mod.get_job(q_reopen)
        assert final.status == "done"
        assert final.outcome == "skipped_duplicate"
        assert len(confirm_called) == 1
    finally:
        app2._begin_shutdown()
        jobs_mod.stop_worker_loop(timeout=2.0)
        root2.destroy()


# ===========================================================================
# EV-873 DEFECT TESTS (fail on pre-r2 snapshot by behavior, pass after r2)
# ===========================================================================


def test_defect_f08_gui_process_queue_reprocesses_failed_and_excludes_cli_failures(iso_queue, tmp_path):
    """EV-873 #2 (F-08): 'Processar Fila' includes draft AND failed items of the GUI queue
    (reprocessing failed with attempt+1 and history preserved), excluding standalone CLI/API failures."""
    import tkinter as tk
    from gui.app import YouTubeTranscriberApp

    # 1. Create a standalone CLI failure (batch_id=None, legacy_queue_id=None) -> MUST NOT appear in GUI queue
    cli_fail_id = jobs_mod.create_job(url="https://example.com/cli-fail", auto_start=False)
    database.claim_specific_queued_job(cli_fail_id, worker_id="cli-w")
    database.finalize_job(cli_fail_id, target_status="failed", error_message="cli boom")

    # 2. Create a GUI queue batch with 1 item that fails (e.g. crash recovery or failure) + 1 new draft
    fail_q = queue_mod.add_item("https://www.youtube.com/watch?v=guifail0001", status="draft")
    bid_old, _ = queue_mod.process_queue([fail_q], auto_start=False)
    database.claim_specific_queued_job(fail_q, worker_id="gui-w")
    vid = add_video("https://www.youtube.com/watch?v=guifail0001", title="gui-fail-item")
    add_history(vid, "erro_transcricao", error_message="first fail")
    database.finalize_job(fail_q, target_status="failed", error_message="first fail", result_video_id=vid)

    draft_q = queue_mod.add_item("https://www.youtube.com/watch?v=guidraft001", status="draft")
    hist_before = len(get_history(limit=50))

    ran = []

    def ok_proc(job):
        ran.append(job.id)
        return {"status": "done", "outcome": "transcribed", "expanded_count": 1}

    jobs_mod.set_process_function(ok_proc)

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    try:
        tree_ids = list(app.queue_tab.queue_tree.get_children())
        assert fail_q in tree_ids
        assert draft_q in tree_ids
        assert cli_fail_id not in tree_ids

        app.queue_tab._process_queue()
        deadline = time.monotonic() + 8.0
        while (app.active_job_id is not None or app.active_batch_id is not None) and time.monotonic() < deadline:
            root.update()
            time.sleep(0.02)

        assert ran == [fail_q, draft_q]
        assert jobs_mod.get_job(fail_q).status == "done"
        assert jobs_mod.get_job(fail_q).attempt == 2
        assert jobs_mod.get_job(draft_q).status == "done"
        assert jobs_mod.get_job(draft_q).attempt == 1
        assert jobs_mod.get_job(cli_fail_id).status == "failed"
        assert len(get_history(limit=50)) == hist_before
    finally:
        app._begin_shutdown()
        jobs_mod.stop_worker_loop(timeout=2.0)
        root.destroy()


def test_defect_gui_cancel_keeps_interrupted_and_unstarted_visible_and_reprocessable(iso_queue):
    """EV-873 #3: Cancelling in the GUI keeps the interrupted item and unstarted items visible
    as draft (attempt unchanged), does NOT auto-restart, and lets 'Processar Fila' run them again."""
    import tkinter as tk
    from gui.app import YouTubeTranscriberApp

    started_1 = threading.Event()
    phase = {"allow_complete": False}
    ran = []

    def controlled_proc(job):
        ran.append(job.id)
        if not phase["allow_complete"]:
            started_1.set()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                cur = jobs_mod.get_job(job.id)
                if cur and (cur.cancel_requested_at is not None or cur.status == "cancelled"):
                    return {"status": "cancelled", "error_message": "Cancelled"}
                time.sleep(0.02)
            return {"status": "done"}
        return {"status": "done", "outcome": "transcribed"}

    jobs_mod.set_process_function(controlled_proc)

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    try:
        ids = queue_mod.add_items(
            [
                "https://www.youtube.com/watch?v=cancel00001",
                "https://www.youtube.com/watch?v=cancel00002",
                "https://www.youtube.com/watch?v=cancel00003",
            ],
            status="draft",
        )
        app.queue_tab.refresh()
        app.queue_tab._process_queue()
        assert started_1.wait(timeout=5.0)
        app.cancel_process()

        deadline = time.monotonic() + 8.0
        while (app.active_job_id is not None or app.active_batch_id is not None) and time.monotonic() < deadline:
            root.update()
            time.sleep(0.02)
        root.update()

        # All 3 must be back in draft, visible in QueueTab, attempt == 1, nothing auto-restarting
        time.sleep(0.3)
        assert [jobs_mod.get_job(i).status for i in ids] == ["draft", "draft", "draft"]
        assert [jobs_mod.get_job(i).attempt for i in ids] == [1, 1, 1]
        tree_ids = list(app.queue_tab.queue_tree.get_children())
        assert tree_ids == ids

        # Reprocessing via 'Processar Fila' runs all 3 to completion
        ran.clear()
        phase["allow_complete"] = True
        app.queue_tab._process_queue()
        deadline = time.monotonic() + 8.0
        while (app.active_job_id is not None or app.active_batch_id is not None) and time.monotonic() < deadline:
            root.update()
            time.sleep(0.02)
        assert ran == ids
        assert [jobs_mod.get_job(i).status for i in ids] == ["done", "done", "done"]
    finally:
        app._begin_shutdown()
        jobs_mod.stop_worker_loop(timeout=2.0)
        root.destroy()


def test_defect_close_right_after_item_finishes_reverts_next_interrupted_and_keeps_prior_cancelled(
    iso_queue, monkeypatch
):
    """EV-873 #4: Closing right after item A finishes and worker starts item B (before UI advances active_job_id)
    must revert BOTH B and C to draft (attempt=1) while keeping A='done' and prior-cancelled X='cancelled'."""
    import tkinter as tk
    from gui.app import YouTubeTranscriberApp

    b_started = threading.Event()
    a_id_holder = {}
    b_id_holder = {}

    def proc(job):
        if job.id == a_id_holder["id"]:
            return {"status": "done", "outcome": "transcribed"}
        if job.id == b_id_holder["id"]:
            b_started.set()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                cur = jobs_mod.get_job(job.id)
                if jobs_mod._stop_event.is_set() or (cur and cur.cancel_requested_at is not None):
                    return {"status": "cancelled", "error_message": "Cancelled"}
                time.sleep(0.02)
            return {"status": "done"}
        return {"status": "done"}

    jobs_mod.set_process_function(proc)

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    try:
        ids = queue_mod.add_items(
            ["https://example.com/ta", "https://example.com/tb", "https://example.com/tc"],
            status="draft",
        )
        a_id, b_id, c_id = ids
        a_id_holder["id"] = a_id
        b_id_holder["id"] = b_id

        # Pause polling so active_job_id stays on `a_id` even after worker finishes A and starts B
        monkeypatch.setattr(app, "_poll_job", lambda: None)
        assert app.start_queue_batch(ids) is True
        bid = app.active_batch_id
        # Add an already-cancelled item X in the same batch (user cancelled it earlier)
        x_id = queue_mod.add_item("https://example.com/tx", status="queued", batch_id=bid)
        jobs_mod.cancel_job(x_id)
        assert jobs_mod.get_job(x_id).status == "cancelled"

        assert b_started.wait(timeout=5.0)
        assert app.active_job_id == a_id  # UI has NOT advanced to B yet!

        monkeypatch.setattr("gui.app.messagebox.askyesno", lambda *a, **k: True)
        app._on_close()

        assert jobs_mod.get_job(a_id).status == "done"
        assert jobs_mod.get_job(b_id).status == "draft" and jobs_mod.get_job(b_id).attempt == 1
        assert jobs_mod.get_job(c_id).status == "draft" and jobs_mod.get_job(c_id).attempt == 1
        assert jobs_mod.get_job(x_id).status == "cancelled"
    finally:
        jobs_mod.stop_worker_loop(timeout=2.0)


def test_defect_revert_batch_on_exit_never_alters_running_owned_by_other_live_process(iso_queue):
    """EV-873 #5: revert_batch_on_exit_atomic must NEVER touch a running job owned by another
    live OS process (preserving status, executor_pid, executor_started_at, cancel_requested_at),
    while reverting remaining queued items of the batch to draft."""
    # Spawn a real external live process
    other_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        time.sleep(0.15)
        # Read other_proc's real Linux start token
        stat_text = Path(f"/proc/{other_proc.pid}/stat").read_text(encoding="utf-8", errors="replace")
        _st, start_tok = database._parse_linux_proc_stat(stat_text)
        boot_id = database._read_linux_boot_id()
        other_started = f"linux:{boot_id}:{start_tok}"
        assert database.is_executor_alive(other_proc.pid, other_started) is True

        j1 = queue_mod.add_item("https://example.com/other1", status="draft")
        j2 = queue_mod.add_item("https://example.com/other2", status="draft")
        bid, _ = queue_mod.process_queue([j1, j2], auto_start=False)

        assert database.claim_next_queued_job(
            worker_id=f"{other_proc.pid}:ext",
            executor_pid=other_proc.pid,
            executor_started_at=other_started,
        ) == j1
        assert jobs_mod.cancel_job(j1) is True  # records cancel_requested_at on running j1

        # Now GUI closes and calls revert_batch_to_draft
        queue_mod.revert_batch_to_draft(bid, interrupted_job_id=j1)

        after_j1 = jobs_mod.get_job(j1)
        after_j2 = jobs_mod.get_job(j2)
        assert after_j1.status == "running"
        assert after_j1.executor_pid == other_proc.pid
        assert after_j1.executor_started_at == other_started
        assert after_j1.cancel_requested_at is not None
        assert after_j2.status == "draft"
    finally:
        other_proc.terminate()
        other_proc.wait(timeout=3)


# ===========================================================================
# EV-876 DEFECT TESTS (fail on EV-875 snapshot by behavior, pass after r3)
# ===========================================================================


def test_defect_direct_download_cancel_does_not_enter_queue_but_close_reverts_to_draft(
    iso_queue, monkeypatch
):
    """EV-876 #1: Cancelling a direct download ('Transcrever agora' / start_urls) must leave items
    'cancelled' (NOT in QueueTab and NOT run by 'Processar Fila'). Closing the window still reverts
    unfinished items to draft in both direct and queue modes."""
    import tkinter as tk
    from gui.app import YouTubeTranscriberApp

    started = threading.Event()
    ran = []

    def proc(job):
        ran.append(job.id)
        started.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = jobs_mod.get_job(job.id)
            if jobs_mod._stop_event.is_set() or (cur and (cur.cancel_requested_at is not None or cur.status == "cancelled")):
                return {"status": "cancelled", "error_message": "Cancelled"}
            time.sleep(0.02)
        return {"status": "done"}

    jobs_mod.set_process_function(proc)

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    try:
        urls = [
            "https://www.youtube.com/watch?v=direct00001",
            "https://www.youtube.com/watch?v=direct00002",
        ]
        assert app.start_urls(urls) is True
        direct_ids = list(app._batch_job_ids)
        assert started.wait(timeout=5.0)
        app.cancel_process()

        deadline = time.monotonic() + 8.0
        while (app.active_job_id is not None or app.active_batch_id is not None) and time.monotonic() < deadline:
            root.update()
            time.sleep(0.02)
        root.update()

        # Both direct-download items MUST remain 'cancelled', NOT in QueueTab
        assert [jobs_mod.get_job(i).status for i in direct_ids] == ["cancelled", "cancelled"]
        assert list(app.queue_tab.queue_tree.get_children()) == []

        # Clicking 'Processar Fila' MUST warn empty and NOT re-run cancelled direct downloads
        warnings = []
        monkeypatch.setattr("gui.tabs.queue_tab.messagebox.showwarning", lambda t, m: warnings.append(m))
        ran.clear()
        app.queue_tab._process_queue()
        assert len(warnings) == 1
        assert ran == []

        # Closing window during a direct download STILL reverts unfinished items to draft
        started.clear()
        urls2 = [
            "https://www.youtube.com/watch?v=direct00003",
            "https://www.youtube.com/watch?v=direct00004",
        ]
        assert app.start_urls(urls2) is True
        close_ids = list(app._batch_job_ids)
        assert started.wait(timeout=5.0)
        monkeypatch.setattr("gui.app.messagebox.askyesno", lambda *a, **k: True)
        app._on_close()
        assert [jobs_mod.get_job(i).status for i in close_ids] == ["draft", "draft"]
    finally:
        jobs_mod.stop_worker_loop(timeout=2.0)


def test_defect_cancel_right_after_item_transition_reverts_interrupted_across_10_repeats_and_busy_db(
    iso_queue, monkeypatch
):
    """EV-876 #2: Cancelling a queue batch right after item A finishes and worker transitions to B
    (while active_job_id still points to A and B finishes 'cancelled' before next _poll_job)
    must revert B and C to 'draft' in 10/10 repeats, retry cleanly on transient SQLite busy,
    preserve 'done' if B finished before cancel took effect, and handle cancel-then-close."""
    import tkinter as tk
    from gui.app import YouTubeTranscriberApp

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    try:
        # 1. Repeat 10 times: cancel right after A -> B transition with window responding
        for rep in range(10):
            b_started = threading.Event()
            b_finished_cancel = threading.Event()
            ids = queue_mod.add_items(
                [
                    f"https://www.youtube.com/watch?v=trA{rep:04d}00",
                    f"https://www.youtube.com/watch?v=trB{rep:04d}00",
                    f"https://www.youtube.com/watch?v=trC{rep:04d}00",
                ],
                status="draft",
            )
            a_id, b_id, c_id = ids

            def proc(job, _a=a_id, _b=b_id, _bs=b_started, _bf=b_finished_cancel):
                if job.id == _a:
                    return {"status": "done", "outcome": "transcribed"}
                if job.id == _b:
                    _bs.set()
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        cur = jobs_mod.get_job(job.id)
                        if cur and (cur.cancel_requested_at is not None or cur.status == "cancelled"):
                            _bf.set()
                            return {"status": "cancelled", "error_message": "Cancelled"}
                        time.sleep(0.01)
                    return {"status": "done"}
                return {"status": "done"}

            jobs_mod.set_process_function(proc)
            # Delay polling until B has already transitioned and cancelled, keeping active_job_id on A
            orig_poll = app._poll_job
            poll_paused = {"v": True}
            monkeypatch.setattr(app, "_poll_job", lambda: None if poll_paused["v"] else orig_poll())

            assert app.start_queue_batch(ids) is True
            assert b_started.wait(timeout=5.0)
            assert app.active_job_id == a_id

            # Cancel while UI still points to A, then wait until B finishes 'cancelled' in DB
            app.cancel_process()
            assert b_finished_cancel.wait(timeout=5.0)
            # Wait briefly for finalize_job to commit status='cancelled' on B
            dl = time.monotonic() + 3.0
            while time.monotonic() < dl:
                jb = jobs_mod.get_job(b_id)
                if jb and jb.status in ("cancelled", "draft"):
                    break
                time.sleep(0.01)

            # Now resume polling and pump Tk until idle
            poll_paused["v"] = False
            monkeypatch.setattr(app, "_poll_job", orig_poll)
            app._poll_job()
            dl2 = time.monotonic() + 5.0
            while (
                app.active_job_id is not None
                or app.active_batch_id is not None
                or bool(getattr(app, "_gui_cancel_revert_ids", None))
            ) and time.monotonic() < dl2:
                root.update()
                time.sleep(0.01)
            root.update()

            assert jobs_mod.get_job(a_id).status == "done", f"rep {rep}: A={jobs_mod.get_job(a_id).status}"
            assert jobs_mod.get_job(b_id).status == "draft", f"rep {rep}: B={jobs_mod.get_job(b_id).status}"
            assert jobs_mod.get_job(b_id).attempt == 1
            assert jobs_mod.get_job(c_id).status == "draft", f"rep {rep}: C={jobs_mod.get_job(c_id).status}"
            assert jobs_mod.get_job(c_id).attempt == 1
            # Clean drafts before next repetition
            queue_mod.clear_queue()

        # 2. Transient SQLite OperationalError during revert: retries without losing the item
        import gui.app as gui_app_mod

        busy_id = queue_mod.add_item("https://www.youtube.com/watch?v=busyrev0001", status="draft")
        queue_mod.process_queue([busy_id], auto_start=False)
        jobs_mod.cancel_job(busy_id)
        assert jobs_mod.get_job(busy_id).status == "cancelled"

        orig_revert = gui_app_mod.revert_cancelled_job_to_draft
        fail_once = {"n": 0}

        def flaky_revert(jid, **kw):
            fail_once["n"] += 1
            if fail_once["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return orig_revert(jid, **kw)

        monkeypatch.setattr(gui_app_mod, "revert_cancelled_job_to_draft", flaky_revert)
        app._gui_cancel_revert_ids.add(busy_id)
        app._drain_gui_cancel_reverts()
        # First attempt hit busy -> still queued for retry
        assert busy_id in app._gui_cancel_revert_ids
        dl3 = time.monotonic() + 3.0
        while busy_id in app._gui_cancel_revert_ids and time.monotonic() < dl3:
            root.update()
            time.sleep(0.02)
        assert jobs_mod.get_job(busy_id).status == "draft"
        monkeypatch.setattr(gui_app_mod, "revert_cancelled_job_to_draft", orig_revert)

        # 3. Item finishing 'done' before cancel takes effect keeps 'done'
        done_id = queue_mod.add_item("https://www.youtube.com/watch?v=donerace001", status="draft")
        queue_mod.process_queue([done_id], auto_start=False)
        database.claim_specific_queued_job(done_id, worker_id="w-done")
        database.finalize_job(done_id, target_status="done", outcome="transcribed")
        app._gui_cancel_revert_ids.add(done_id)
        app._drain_gui_cancel_reverts()
        assert jobs_mod.get_job(done_id).status == "done"
        assert done_id not in app._gui_cancel_revert_ids

        # 4. Cancel then close immediately still reverts interrupted item to draft
        c_started = threading.Event()
        cc_ids = queue_mod.add_items(
            [
                "https://www.youtube.com/watch?v=cclose00001",
                "https://www.youtube.com/watch?v=cclose00002",
            ],
            status="draft",
        )

        def proc_cc(job):
            c_started.set()
            dl = time.monotonic() + 5.0
            while time.monotonic() < dl:
                cur = jobs_mod.get_job(job.id)
                if jobs_mod._stop_event.is_set() or (cur and cur.cancel_requested_at is not None):
                    return {"status": "cancelled", "error_message": "Cancelled"}
                time.sleep(0.01)
            return {"status": "done"}

        jobs_mod.set_process_function(proc_cc)
        assert app.start_queue_batch(cc_ids) is True
        assert c_started.wait(timeout=5.0)
        app.cancel_process()
        monkeypatch.setattr("gui.app.messagebox.askyesno", lambda *a, **k: True)
        app._on_close()
        assert [jobs_mod.get_job(i).status for i in cc_ids] == ["draft", "draft"]
    finally:
        jobs_mod.stop_worker_loop(timeout=2.0)
        try:
            root.destroy()
        except Exception:
            pass




@pytest.fixture
def plain_db(tmp_path, monkeypatch):
    from config import Config
    monkeypatch.setenv("YT_TRANSCRIBER_DATA_DIR", str(tmp_path / "d"))
    Config._instance = None
    init_database()
    yield
    Config._instance = None


def test_queue_view_matches_the_gui_queue_items(plain_db):
    from app import queue
    ids = queue.add_items([f"https://exemplo.com/{n}" for n in range(4)])
    queue.process_queue(ids[:2], auto_start=False)
    queue.pause_item(ids[1])
    queue.add_item("https://exemplo.com/api", status="queued", auto_start=False)  # da CLI ou da API: fora da tela
    view = queue.queue_view()
    assert [row.id for row in view] == [job.id for job in queue.list_gui_queue_items()] == ids
    assert [(row.status, row.paused) for row in view] == [
        ("queued", False), ("queued", True), ("draft", False), ("draft", False)]


def test_pause_and_resume_touch_only_batches_with_waiting_items(plain_db):
    from app import queue
    a, b = queue.add_items(["https://exemplo.com/a", "https://exemplo.com/b"])
    assert queue.pause_queue() == 0
    queue.process_queue([a], auto_start=False)
    queue.process_queue([b], auto_start=False)
    assert queue.pause_queue() == 2 and all(row.held for row in queue.queue_view())
    assert queue.pause_queue() == 0
    assert queue.resume_queue(auto_start=False) == 2 and not any(row.held for row in queue.queue_view())


def test_remove_items_keeps_running_and_finished(plain_db):
    from app import queue
    from database import _connect
    ids = queue.add_items([f"https://exemplo.com/{n}" for n in range(5)])
    with _connect() as conn:
        for job_id, status in zip(ids, ("draft", "queued", "failed", "running", "done")):
            conn.execute("UPDATE jobs SET status = ? WHERE id = ?", (status, job_id))
    assert queue.remove_items(ids) == 3
    with _connect() as conn:
        assert [i for i, in conn.execute("SELECT id FROM jobs ORDER BY position")] == ids[3:]
