"""Regression tests for GUI-PERF-014: job cancellation, download abort, and clean app shutdown.

Organized into two sections:
  A. Defect reproduction tests (EV-824, EV-828, EV-836, queue confirmation on close,
     worker-loop claim race, FFmpeg/preprocess interruption): use only pre-existing APIs
     so every one of them runs on the pre-fix codebase and fails on the behavioral assertion.
  B. New-contract tests (`test_new_contract_*`): exercise new helpers introduced by GUI-PERF-014.
"""

import gc
import http.server
import os
import shutil
import socketserver
import sqlite3
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import jobs as jobs_mod
from app.jobs import (
    cancel_job,
    create_batch_job,
    create_job,
    get_job,
    set_process_function,
)
from config import Config
from core.audio import AudioProcessor
from core.downloader import Downloader
from core.worker import TranscriberWorker
from app.queue import add_item as queue_add_item, list_items as queue_list_items
from database import (
    add_video,
    get_history,
    init_database,
    save_transcription,
    set_setting,
    update_job_fields,
)
from utils import runtime_stats


def _reset_children_if_supported():
    fn = getattr(runtime_stats, "reset_child_shutdown", None)
    if callable(fn):
        fn()


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    gc.collect()
    _reset_children_if_supported()
    db = tmp_path / "cancel-test.db"
    cfg = Config()
    monkeypatch.setattr(cfg, "db_path", db)
    monkeypatch.setattr(cfg, "data_dir", tmp_path)
    Config._instance = cfg
    init_database()
    set_process_function(None)
    jobs_mod.stop_worker_loop(timeout=2.0)
    if hasattr(jobs_mod, "_stop_event"):
        jobs_mod._stop_event.clear()
    yield
    jobs_mod.stop_worker_loop(timeout=2.0)
    set_process_function(None)
    _reset_children_if_supported()
    gc.collect()


def _write_wav(path: Path, duration_sec: float = 1.0) -> Path:
    nframes = int(16000 * duration_sec)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * nframes)
    return path


def _make_real_mp4(path: Path, duration_sec: float = 4.0) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "testsrc2=s=320x240:d=4",
            "-f", "lavfi", "-i", "sine=f=440:d=4",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
            "-shortest", str(path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return path


def _start_throttled_http_server(directory: Path, chunk_size: int = 8192, delay_s: float = 0.05):
    bytes_sent = {"total": 0}

    class ThrottledHandler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self):
            target = (directory / self.path.lstrip("/")).resolve()
            if not target.is_file():
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(target.stat().st_size))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self):
            target = (directory / self.path.lstrip("/")).resolve()
            if not target.is_file():
                self.send_response(404)
                self.end_headers()
                return
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            try:
                for off in range(0, len(data), chunk_size):
                    piece = data[off : off + chunk_size]
                    self.wfile.write(piece)
                    self.wfile.flush()
                    bytes_sent["total"] += len(piece)
                    time.sleep(delay_s)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def log_message(self, format, *args):
            pass

    class ReusableTCPServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    srv = ReusableTCPServer(("127.0.0.1", 0), ThrottledHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port, bytes_sent


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


# ===========================================================================
# SECTION A — Defect reproduction tests (must fail by behavior on old code)
# ===========================================================================


@pytest.mark.parametrize("outcome", ["done", "failed_return", "exception"])
def test_cancel_accepted_just_before_terminal_write_never_overwritten(monkeypatch, outcome):
    """EV-824: If cancel_job returns True just before terminal write (done or failed),
    final status MUST stay cancelled and log must never contain 'Job finished: done'."""
    jid = create_job(path="/tmp/fake_local.wav", auto_start=False)
    cancel_returned = []
    intercepted = {"done": False}

    def fake_process(job):
        if outcome == "exception":
            raise RuntimeError("boom during processing")
        if outcome == "failed_return":
            return {"status": "failed", "error_message": "worker failed"}
        return {"status": "done", "expanded_count": 1}

    set_process_function(fake_process)

    orig_update = jobs_mod.update_job_fields
    orig_finalize = getattr(jobs_mod, "finalize_job", None)

    def intercept_before_terminal(*args, **kwargs):
        if not intercepted["done"]:
            status_arg = kwargs.get("status") or kwargs.get("target_status")
            if status_arg in ("done", "failed"):
                intercepted["done"] = True
                cancel_returned.append(cancel_job(jid))
        if orig_finalize is not None and "target_status" in kwargs:
            return orig_finalize(*args, **kwargs)
        return orig_update(*args, **kwargs)

    monkeypatch.setattr(jobs_mod, "update_job_fields", intercept_before_terminal)
    if orig_finalize is not None:
        monkeypatch.setattr(jobs_mod, "finalize_job", intercept_before_terminal)

    jobs_mod._run_one_job(jid)
    final_job = get_job(jid)

    assert cancel_returned == [True]
    assert final_job is not None
    assert final_job.status == "cancelled"
    assert final_job.finished_at is not None
    assert "Job finished: done" not in (final_job.log_tail or "")


def test_cancel_after_job_finished_returns_false_and_preserves_state():
    """Once a job is done, cancel_job returns False and does not mutate it."""
    jid = create_job(path="/tmp/done_local.wav", auto_start=False)
    set_process_function(lambda job: {"status": "done", "expanded_count": 1})
    jobs_mod._run_one_job(jid)

    before = get_job(jid)
    assert before.status == "done"
    assert cancel_job(jid) is False
    after = get_job(jid)
    assert after.status == "done"
    assert after.finished_at == before.finished_at


def test_cancel_before_processar_lista_is_not_cleared(monkeypatch):
    """Calling worker.cancelar() right before processar_lista must NOT be wiped."""
    called = []
    worker = TranscriberWorker(lambda _: None, lambda _: None, lambda: None)
    monkeypatch.setattr(worker, "processar_url", lambda u: called.append(u) or "success")
    monkeypatch.setattr(worker, "processar_arquivo_local", lambda p: called.append(p) or "success")
    monkeypatch.setattr("core.url_resolver.expand_input_urls", lambda urls, **kw: called.append("expand") or urls)

    worker.cancelar()
    summary = worker.processar_lista(["https://example.com/never"])
    assert summary["cancelled"] is True
    assert summary["success"] == 0
    assert called == []


def test_cancel_job_a_never_cancels_active_worker_for_job_b():
    """Cancelling job A must never call cancelar() on an active worker belonging to job B."""
    jid_a = create_job(path="/tmp/job_a.wav", auto_start=False)
    jid_b = create_job(path="/tmp/job_b.wav", auto_start=False)
    # Only one row may be 'running' in SQLite (idx_jobs_single_running);
    # simulate job A running in DB while in-memory _active_worker belongs to job B.
    update_job_fields(jid_a, status="running")

    cancelled_b = []
    fake_worker_b = SimpleNamespace(cancelar=lambda: cancelled_b.append(True))
    with jobs_mod._lock:
        jobs_mod._active_worker = fake_worker_b
        if hasattr(jobs_mod, "_active_worker_job_id"):
            jobs_mod._active_worker_job_id = jid_b
    try:
        assert cancel_job(jid_a) is True
        assert cancelled_b == [], "Cancelling job A wrongly cancelled active worker for job B"
    finally:
        with jobs_mod._lock:
            jobs_mod._active_worker = None
            if hasattr(jobs_mod, "_active_worker_job_id"):
                jobs_mod._active_worker_job_id = None


@pytest.mark.parametrize("mode", ["audio", "video", "streaming"])
def test_cancel_during_slow_local_download_aborts_cleanly_and_preserves_files(
    tmp_path, monkeypatch, mode
):
    """EV-828: Cancel during slow HTTP transfer in audio/video/streaming aborts within 2s,
    no conversion/transcription/fallback, no erro_download in history, preserves pre-existing
    files (even same video_id .part) and unrelated files created during download."""
    media_dir = tmp_path / "srv"
    out_dir = tmp_path / "out"
    media_dir.mkdir()
    out_dir.mkdir()

    _make_real_mp4(media_dir / "slowvid.mp4", duration_sec=4.0)

    pre_part = out_dir / "slowvid.f140.m4a.part"
    pre_part.write_bytes(b"PRE_EXISTING_PART_DATA")
    pre_keep = out_dir / "slowvid.txt"
    pre_keep.write_bytes(b"PRE_EXISTING_NOTE")
    unrelated = out_dir / "other_program.tmp"

    srv, port, _bytes_sent = _start_throttled_http_server(media_dir, chunk_size=8192, delay_s=0.05)
    url = f"http://127.0.0.1:{port}/slowvid.mp4"

    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    set_setting("output_dir", str(out_dir))
    set_setting("ffmpeg_path", ffmpeg_bin)
    set_setting("keep_video", "1" if mode == "video" else "0")
    set_setting("keep_audio", "0")
    set_setting("use_streaming_pipeline", "1" if mode == "streaming" else "0")
    set_setting("notifications_enabled", "0")
    set_setting("asr_audio_preprocess", "off")

    conv_or_tr_called = []
    fallback_called = []
    monkeypatch.setattr(
        "core.audio.AudioProcessor.extract_audio",
        lambda *a, **k: conv_or_tr_called.append("extract_audio") or None,
    )
    monkeypatch.setattr(
        "core.audio.AudioProcessor.normalize_audio",
        lambda *a, **k: conv_or_tr_called.append("normalize_audio") or None,
    )
    monkeypatch.setattr(
        "core.transcriber.Transcriber.transcribe",
        lambda *a, **k: conv_or_tr_called.append("transcribe") or None,
    )
    if mode == "streaming":
        monkeypatch.setattr(
            Downloader,
            "download_audio",
            lambda *a, **k: fallback_called.append("download_audio") or (None, None),
        )
        monkeypatch.setattr(
            Downloader,
            "download_video",
            lambda *a, **k: fallback_called.append("download_video") or (None, None),
        )

    jid = create_batch_job([(None, url)], auto_start=False)
    cancel_at = {"t": None}
    orig_update_prog = jobs_mod.update_progress

    def watch_progress(job_id, prog):
        orig_update_prog(job_id, prog)
        if (
            job_id == jid
            and cancel_at["t"] is None
            and isinstance(prog, dict)
            and prog.get("stage") == "download"
            and (prog.get("percent", 0) or 0) >= 1
        ):
            unrelated.write_bytes(b"OTHER_PROGRAM_DATA")
            cancel_at["t"] = time.monotonic()
            assert cancel_job(jid) is True

    monkeypatch.setattr(jobs_mod, "update_progress", watch_progress)

    try:
        jobs_mod._run_one_job(jid)
        elapsed_after_cancel = time.monotonic() - cancel_at["t"] if cancel_at["t"] else 99.0

        job = get_job(jid)
        assert cancel_at["t"] is not None, "Never observed download progress >= 1%"
        assert elapsed_after_cancel <= 2.5, f"Download took too long to abort: {elapsed_after_cancel:.2f}s"
        assert job.status == "cancelled"
        assert conv_or_tr_called == [], f"Unexpected post-cancel stages: {conv_or_tr_called}"
        assert fallback_called == [], f"Unexpected fallback after streaming cancel: {fallback_called}"

        assert not (out_dir / "slowvid.mp4").exists()
        assert not (out_dir / "slowvid.wav").exists()
        assert not (out_dir / "slowvid.tmp.wav").exists()

        assert pre_part.read_bytes() == b"PRE_EXISTING_PART_DATA"
        assert pre_keep.read_bytes() == b"PRE_EXISTING_NOTE"
        assert unrelated.read_bytes() == b"OTHER_PROGRAM_DATA"

        hist = get_history(limit=20)
        assert not any(row[4] == "erro_download" for row in hist), f"Unexpected erro_download in history: {hist}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_ffmpeg_preprocess_interruptible_without_output(tmp_path):
    """_run_preprocess_graph must abort within < 2s when cancelled even if FFmpeg emits no output."""
    wav = _write_wav(tmp_path / "in.wav", duration_sec=1.0)
    fake_ffmpeg = tmp_path / "fake_ffmpeg.py"
    fake_ffmpeg.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(4)\n", encoding="utf-8")
    fake_ffmpeg.chmod(0o755)

    cancelled = {"flag": False}

    def trigger_cancel():
        time.sleep(0.25)
        cancelled["flag"] = True

    proc = AudioProcessor(ffmpeg_path=str(fake_ffmpeg))
    t = threading.Thread(target=trigger_cancel)
    t0 = time.monotonic()
    t.start()
    ok, reason = proc._run_preprocess_graph(str(wav), "highpass=f=80", cancel_check=lambda: cancelled["flag"])
    dt = time.monotonic() - t0
    t.join(timeout=2.0)
    assert ok is False
    assert reason == "cancelled"
    assert dt < 2.0, f"_run_preprocess_graph blocked too long on cancel: {dt:.2f}s"


def test_shutdown_blocks_claiming_next_queued_job_deterministically(monkeypatch):
    """Force shutdown EXACTLY between the outer _stop_event check and claim_next_queued_job.
    Fails on the old code and fails if the check under _claim_lock is removed."""
    j1 = create_job(path="/tmp/q1.wav", auto_start=False)
    j2 = create_job(path="/tmp/q2.wav", auto_start=False)

    j1_done = threading.Event()
    shutdown_thread_holder = []

    def process_fn(job):
        if job.id == j1:
            j1_done.set()
            return {"status": "done"}
        return {"status": "done"}

    set_process_function(process_fn)

    raced = {"done": False}

    def intercept_between_check_and_claim():
        if j1_done.is_set() and not raced["done"]:
            raced["done"] = True
            # Trigger stop RIGHT HERE — after `while not _stop_event.is_set():`
            # and BEFORE `with _claim_lock: claim_next_queued_job(...)`!
            def _do_stop():
                fn = getattr(jobs_mod, "shutdown_worker_for_exit", None)
                if callable(fn):
                    fn(None, timeout=5.0)
                else:
                    jobs_mod.stop_worker_loop(timeout=5.0)

            st = threading.Thread(target=_do_stop)
            st.start()
            shutdown_thread_holder.append(st)
            # Wait until _stop_event is definitely set before returning to _worker_loop
            deadline = time.monotonic() + 2.0
            while not jobs_mod._stop_event.is_set() and time.monotonic() < deadline:
                time.sleep(0.005)

    monkeypatch.setattr(jobs_mod, "_before_worker_claim", intercept_between_check_and_claim)
    jobs_mod.start_worker_loop()
    assert j1_done.wait(timeout=5.0)

    # Wait for shutdown thread to be spawned and complete
    deadline = time.monotonic() + 5.0
    while not shutdown_thread_holder and time.monotonic() < deadline:
        time.sleep(0.02)
    assert shutdown_thread_holder, "Did not hit the gap between stop check and claim"
    shutdown_thread_holder[0].join(timeout=5.0)

    assert get_job(j2).status == "queued", (
        f"Second queued job was claimed despite shutdown before claim: status={get_job(j2).status}"
    )


def test_on_close_with_queue_batch_stops_child_no_deadlock_resets_queue_pending(tmp_path, monkeypatch):
    """EV-836: Closing the window with confirmation during a queue batch:
    - uses real Tk mainloop so pre-fix code reaches the actual assertions
    - finishes in <= 10s without Tk deadlock
    - leaves no whisper-cli child running
    - resets cancelled queue item to 'pending' with retry_count == 0
    - does not start the next queued job
    - refusing close cancels nothing."""
    import tkinter as tk
    from gui.app import YouTubeTranscriberApp

    wav1 = _write_wav(tmp_path / "q_item1.wav", duration_sec=2.0)
    wav2 = _write_wav(tmp_path / "q_item2.wav", duration_sec=2.0)
    pid_file = tmp_path / "child.pid"

    fake_whisper = tmp_path / "fake_whisper.py"
    fake_whisper.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys, time\n"
        "if '-h' in sys.argv:\n"
        "    print('  -pp, --print-progress\\n  -ng, --no-gpu\\n')\n"
        "    sys.exit(0)\n"
        f"with open({str(pid_file)!r}, 'w') as fh:\n"
        "    fh.write(str(os.getpid()))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    fake_whisper.chmod(0o755)

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    set_setting("output_dir", str(out_dir))
    set_setting("ffmpeg_path", shutil.which("ffmpeg") or "ffmpeg")
    set_setting("whisper_cli", str(fake_whisper))
    set_setting("whisper_model", "ggml-small.bin")
    set_setting("whisper_use_gpu", "0")
    set_setting("whisper_vad_enabled", "0")
    set_setting("notifications_enabled", "0")
    set_setting("asr_audio_preprocess", "off")

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    q1 = queue_add_item(str(wav1), input_type="local", status="draft")
    q2 = queue_add_item(str(wav2), input_type="local", status="draft")
    state = {"child_pid": None, "other_job": None, "close_s": None, "err": None, "refuse_ok": False}

    def poll_for_child():
        if pid_file.exists():
            state["child_pid"] = int(pid_file.read_text().strip())
            state["other_job"] = create_job(path=str(wav2), auto_start=False)
            try:
                # 1. Refusing close must NOT cancel anything
                monkeypatch.setattr("gui.app.messagebox.askyesno", lambda *a, **k: False)
                app._on_close()
                state["refuse_ok"] = (
                    _pid_alive(state["child_pid"])
                    and get_job(app.active_job_id).status == "running"
                )
                # 2. Confirming close
                monkeypatch.setattr("gui.app.messagebox.askyesno", lambda *a, **k: True)
                t0 = time.monotonic()
                app._on_close()
                state["close_s"] = time.monotonic() - t0
            except BaseException as exc:
                state["err"] = exc
                try:
                    root.destroy()
                except Exception:
                    pass
            return
        root.after(25, poll_for_child)

    def fail_timeout():
        if state["child_pid"] is None:
            state["err"] = TimeoutError("Subprocess did not start within 10s")
            try:
                root.destroy()
            except Exception:
                pass

    root.after(10, lambda: app.start_queue_batch([q1, q2]))
    root.after(30, poll_for_child)
    root.after(10000, fail_timeout)

    try:
        root.mainloop()
        if state["err"] is not None:
            raise state["err"]
        assert state["child_pid"] is not None
        assert state["refuse_ok"] is True
        assert state["close_s"] is not None and state["close_s"] <= 10.0

        time.sleep(0.1)
        assert not _pid_alive(state["child_pid"]), f"Child process {state['child_pid']} left orphan after _on_close"
        assert get_job(state["other_job"]).status == "queued"

        items_by_id = {j.id: j for j in queue_list_items(statuses=("draft", "queued", "running", "cancelled", "failed"), limit=100)}
        assert items_by_id[q1].status == "draft", f"Cancelled queue item should return to draft, got {items_by_id[q1].status}"
        assert items_by_id[q1].attempt == 1, f"Cancelled queue item must not increment attempt, got {items_by_id[q1].attempt}"
        assert items_by_id[q2].status == "draft", f"Unstarted queue item should return to draft, got {items_by_id[q2].status}"
        assert items_by_id[q2].attempt == 1
    finally:
        if state["child_pid"] and _pid_alive(state["child_pid"]):
            try:
                os.kill(state["child_pid"], 9)
            except OSError:
                pass


def test_close_during_pending_confirmation_keeps_queue_items_pending_and_user_decline_skips(
    tmp_path, monkeypatch
):
    """Closing the app while worker awaits duplicate confirmation on item 1 of 3:
    - all 3 queue items remain 'pending' (retry_count == 0), none marked 'skipped', items 2 & 3 never start.
    Real user decline ('No') still marks the item 'skipped'."""
    import tkinter as tk
    from gui.app import YouTubeTranscriberApp

    w1 = _write_wav(tmp_path / "dup1.wav", duration_sec=1.0)
    w2 = _write_wav(tmp_path / "dup2.wav", duration_sec=1.0)
    w3 = _write_wav(tmp_path / "dup3.wav", duration_sec=1.0)

    # Seed existing transcriptions for all 3 paths so confirm_duplicate is triggered on item 1
    for p in (w1, w2, w3):
        vid = add_video(str(p), title=p.stem)
        save_transcription(vid, "existing text", language="pt", model="small")

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    set_setting("output_dir", str(out_dir))
    set_setting("ffmpeg_path", shutil.which("ffmpeg") or "ffmpeg")
    set_setting("notifications_enabled", "0")
    set_setting("asr_audio_preprocess", "off")

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    q1 = queue_add_item(str(w1), input_type="local", status="draft")
    q2 = queue_add_item(str(w2), input_type="local", status="draft")
    q3 = queue_add_item(str(w3), input_type="local", status="draft")

    # Replace _pump_confirms so the confirm dialog stays pending (waiting on done.wait)
    from app.interactions import list_pending_interactions

    if getattr(app, "_confirm_pump_id", None) is not None:
        try:
            root.after_cancel(app._confirm_pump_id)
        except Exception:
            pass
        app._confirm_pump_id = None
    if getattr(app, "_idle_interaction_id", None) is not None:
        try:
            root.after_cancel(app._idle_interaction_id)
        except Exception:
            pass
        app._idle_interaction_id = None
    if hasattr(app, "_ensure_confirm_pump"):
        app._ensure_confirm_pump = lambda: None
    if hasattr(app, "_ensure_idle_interaction_check"):
        app._ensure_idle_interaction_check = lambda: None

    state = {"closed": False, "err": None}

    def check_and_close():
        pending_ready = len(list_pending_interactions()) >= 1
        if pending_ready:
            try:
                monkeypatch.setattr("gui.app.messagebox.askyesno", lambda *a, **k: True)
                app._on_close()
                state["closed"] = True
            except BaseException as exc:
                state["err"] = exc
                try:
                    root.destroy()
                except Exception:
                    pass
            return
        root.after(20, check_and_close)

    def fail_timeout():
        if not state["closed"]:
            state["err"] = TimeoutError("Confirmation did not become pending")
            try:
                root.destroy()
            except Exception:
                pass

    root.after(10, lambda: app.start_queue_batch([q1, q2, q3]))
    root.after(30, check_and_close)
    root.after(8000, fail_timeout)
    root.mainloop()

    if state["err"] is not None:
        raise state["err"]
    assert state["closed"] is True

    items_by_id = {j.id: j for j in queue_list_items(statuses=("draft", "queued", "running", "cancelled", "done", "failed"), limit=100)}
    assert (items_by_id[q1].status, items_by_id[q1].attempt) == ("draft", 1), f"Item 1 must return to draft with attempt=1, got {items_by_id[q1]}"
    assert (items_by_id[q2].status, items_by_id[q2].attempt) == ("draft", 1), f"Item 2 must never have started, got {items_by_id[q2]}"
    assert (items_by_id[q3].status, items_by_id[q3].attempt) == ("draft", 1), f"Item 3 must never have started, got {items_by_id[q3]}"

    # Real user decline (not shutdown) still marks item as 'skipped'
    statuses = []
    worker = TranscriberWorker(
        lambda *a, **k: None,
        lambda *a, **k: None,
        lambda *a, **k: None,
        queue_status_callback=lambda qid, st: statuses.append((qid, st)),
        confirm_callback=lambda _t, _m: False,
    )
    summary = worker.processar_lista([(q1, str(w1), "local")])
    assert summary["skipped"] == 1
    assert summary["cancelled"] is False
    assert (q1, "skipped") in statuses


# ===========================================================================
# SECTION B — New-contract tests (API introduced by GUI-PERF-014)
# ===========================================================================


def test_new_contract_finalize_job_does_not_overwrite_already_terminal_job():
    """finalize_job must return None and leave an already-terminal job untouched."""
    jid = create_job(path="/tmp/already_done.wav", auto_start=False)
    set_process_function(lambda job: {"status": "done", "expanded_count": 1})
    jobs_mod._run_one_job(jid)
    before = get_job(jid)
    assert before.status == "done"

    res = jobs_mod.finalize_job(
        jid,
        target_status="failed",
        finished_at=before.finished_at,
        error_message="late error",
    )
    assert res is None
    after = get_job(jid)
    assert after.status == "done"
    assert after.error_message == before.error_message


def test_new_contract_progress_hook_checks_cancel_without_progress_callback():
    """Downloader._progress_hook checks cancel_check before returning when progress_callback is None."""
    from core.downloader import DownloadCancelled

    dl = Downloader(progress_callback=None, logger=None, cancel_check=lambda: True)
    with pytest.raises(DownloadCancelled):
        dl._progress_hook({"status": "downloading", "downloaded_bytes": 1024, "total_bytes": 10000})


def test_new_contract_ffmpeg_conversion_interruptible_without_output(tmp_path):
    """AudioProcessor._run_ffmpeg_conversion aborts within < 2s on cancel even with silent stderr."""
    sleeper = "import time\ntime.sleep(4)\n"
    cancelled = {"flag": False}

    def trigger_cancel():
        time.sleep(0.25)
        cancelled["flag"] = True

    proc = AudioProcessor(ffmpeg_path=sys.executable, cancel_check=lambda: cancelled["flag"])
    t = threading.Thread(target=trigger_cancel)
    t0 = time.monotonic()
    t.start()
    ok, _ = proc._run_ffmpeg_conversion(
        [sys.executable, "-c", sleeper],
        str(tmp_path / "never.wav"),
        cwd=str(tmp_path),
    )
    dt = time.monotonic() - t0
    t.join(timeout=2.0)
    assert ok is False
    assert dt < 2.0, f"_run_ffmpeg_conversion blocked too long on cancel: {dt:.2f}s"


def test_new_contract_shutdown_under_locked_db_and_rejects_late_children():
    """Even when SQLite is locked by BEGIN IMMEDIATE, shutdown cancels in-memory worker,
    stops active children within deadline, and rejects children opened after shutdown started."""
    from utils.runtime_stats import register_child, reset_child_shutdown

    reset_child_shutdown()
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    assert register_child(sleeper) is True
    cancelled_mem = []
    fake_worker = SimpleNamespace(cancelar=lambda: cancelled_mem.append(True))

    jid = create_job(path="/tmp/locked_db_job.wav", auto_start=False)
    update_job_fields(jid, status="running")

    with jobs_mod._lock:
        jobs_mod._active_worker = fake_worker
        jobs_mod._active_worker_job_id = jid

    lock_conn = sqlite3.connect(str(Config().db_path))
    lock_conn.execute("BEGIN IMMEDIATE")
    lock_conn.execute("UPDATE jobs SET expanded_count = 1 WHERE id = ?", (jid,))
    try:
        t0 = time.monotonic()
        jobs_mod.shutdown_worker_for_exit(jid, timeout=3.0)
        elapsed = time.monotonic() - t0

        assert elapsed <= 5.0
        assert cancelled_mem == [True]
        assert sleeper.poll() is not None, "Child process survived shutdown under locked DB"

        late = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        assert register_child(late) is False
        assert late.poll() is not None
    finally:
        lock_conn.rollback()
        lock_conn.close()
        with jobs_mod._lock:
            jobs_mod._active_worker = None
            jobs_mod._active_worker_job_id = None
        reset_child_shutdown()


def test_new_contract_close_during_pending_confirmation_under_locked_db(tmp_path, monkeypatch):
    """Even if SQLite is locked when _on_close runs during a pending confirmation,
    in-memory cancellation takes effect before waking _confirm_action so no item is skipped."""
    import tkinter as tk
    from gui.app import YouTubeTranscriberApp

    w1 = _write_wav(tmp_path / "lck1.wav", duration_sec=1.0)
    w2 = _write_wav(tmp_path / "lck2.wav", duration_sec=1.0)
    w3 = _write_wav(tmp_path / "lck3.wav", duration_sec=1.0)
    for p in (w1, w2, w3):
        vid = add_video(str(p), title=p.stem)
        save_transcription(vid, "existing text", language="pt", model="small")

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    set_setting("output_dir", str(out_dir))
    set_setting("ffmpeg_path", shutil.which("ffmpeg") or "ffmpeg")
    set_setting("notifications_enabled", "0")
    set_setting("asr_audio_preprocess", "off")

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    q1 = queue_add_item(str(w1), input_type="local", status="draft")
    q2 = queue_add_item(str(w2), input_type="local", status="draft")
    q3 = queue_add_item(str(w3), input_type="local", status="draft")

    from app.interactions import list_pending_interactions

    if getattr(app, "_confirm_pump_id", None) is not None:
        try:
            root.after_cancel(app._confirm_pump_id)
        except Exception:
            pass
        app._confirm_pump_id = None
    if getattr(app, "_idle_interaction_id", None) is not None:
        try:
            root.after_cancel(app._idle_interaction_id)
        except Exception:
            pass
        app._idle_interaction_id = None
    if hasattr(app, "_ensure_confirm_pump"):
        app._ensure_confirm_pump = lambda: None
    if hasattr(app, "_ensure_idle_interaction_check"):
        app._ensure_idle_interaction_check = lambda: None

    state = {"closed": False, "err": None}

    def check_and_close():
        pending_ready = len(list_pending_interactions()) >= 1
        if pending_ready:
            lock_conn = sqlite3.connect(str(Config().db_path), check_same_thread=False)
            lock_conn.execute("BEGIN IMMEDIATE")
            lock_conn.execute("UPDATE jobs SET expanded_count = expanded_count WHERE id = ?", (q1,))

            def release_later():
                time.sleep(0.5)
                lock_conn.rollback()
                lock_conn.close()

            releaser = threading.Thread(target=release_later, daemon=True)
            releaser.start()
            try:
                monkeypatch.setattr("gui.app.messagebox.askyesno", lambda *a, **k: True)
                app._on_close()
                state["closed"] = True
            except BaseException as exc:
                state["err"] = exc
                try:
                    root.destroy()
                except Exception:
                    pass
            finally:
                releaser.join(timeout=2.0)
            return
        root.after(20, check_and_close)

    def fail_timeout():
        if not state["closed"]:
            state["err"] = TimeoutError("Confirmation did not become pending")
            try:
                root.destroy()
            except Exception:
                pass

    root.after(10, lambda: app.start_queue_batch([q1, q2, q3]))
    root.after(30, check_and_close)
    root.after(8000, fail_timeout)
    root.mainloop()

    if state["err"] is not None:
        raise state["err"]
    assert state["closed"] is True

    items_by_id = {j.id: j for j in queue_list_items(statuses=("draft", "queued", "running", "cancelled", "done", "failed"), limit=100)}
    assert (items_by_id[q1].status, items_by_id[q1].attempt) == ("draft", 1), f"Item 1 must remain draft, got {items_by_id[q1]}"
    assert (items_by_id[q2].status, items_by_id[q2].attempt) == ("draft", 1), f"Item 2 must never have started, got {items_by_id[q2]}"
    assert (items_by_id[q3].status, items_by_id[q3].attempt) == ("draft", 1), f"Item 3 must never have started, got {items_by_id[q3]}"

