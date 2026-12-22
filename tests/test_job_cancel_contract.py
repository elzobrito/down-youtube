"""Contract and defect tests for QT-02C: effective cancellation, process groups,
ownership guards, recovery, cookie privacy, and schema v5 migration.

Tests named ``test_defect_*`` reproduce D1–D5 on the pre-QT-02C snapshot by
behavior (no ImportError on pre-QT-02C code) and pass after QT-02C.
"""

from __future__ import annotations

import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import wave
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from config import Config, DATA_DIR_ENV_VAR
from database import init_database, set_setting


@pytest.fixture
def iso_db(tmp_path, monkeypatch):
    iso = tmp_path / "iso_cancel"
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    Config._instance = None
    init_database()
    yield tmp_path, iso
    from app import jobs as jobs_mod

    jobs_mod.stop_worker_loop(timeout=3.0)
    jobs_mod.set_process_function(None)
    try:
        from app import interactions as inter_mod
        inter_mod.reset_interactions()
    except ImportError:
        pass
    Config._instance = None


def _start_blackhole_tcp_server():
    """TCP server that accepts connections and never sends any bytes (reproduces D1)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]
    stop_ev = threading.Event()
    conns = []

    def _accept():
        srv.settimeout(0.1)
        while not stop_ev.is_set():
            try:
                c, _ = srv.accept()
                conns.append(c)
            except socket.timeout:
                continue
            except OSError:
                break

    t = threading.Thread(target=_accept, daemon=True)
    t.start()

    def _close():
        stop_ev.set()
        try:
            srv.close()
        except OSError:
            pass
        for c in conns:
            try:
                c.close()
            except OSError:
                pass
        t.join(timeout=1.0)

    return port, _close


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rparen = stat.rfind(")")
        if rparen != -1:
            state = stat[rparen + 2 :].split()[0]
            if state in ("Z", "X", "x"):
                return False
    except OSError:
        return False
    return True


def _wait_pid_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _is_pid_alive(pid)


# ===========================================================================
# DEFECT REPRODUCTION TESTS (D1–D5): fail on pre-QT-02C by behavior
# ===========================================================================


def test_defect_d1_hung_server_cancel_video_and_playlist_under_12s(iso_db):
    """D1: Server accepts TCP connection and never responds; cancelling video download
    and playlist resolution must finish in <= 12 s (pre-QT-02C took ~19 s)."""
    from core.downloader import Downloader
    from core.url_resolver import expand_playlist_entries_with_metadata

    tmp_path, _iso = iso_db
    port, close_srv = _start_blackhole_tcp_server()
    url = f"http://127.0.0.1:{port}/hung_video.mp4"

    try:
        # Subcase A: video download cancelled after 0.5 s
        cancel_flag = threading.Event()
        dl = Downloader(cancel_check=cancel_flag.is_set)

        def _trigger_cancel():
            time.sleep(0.5)
            cancel_flag.set()

        t = threading.Thread(target=_trigger_cancel, daemon=True)
        t.start()
        t0 = time.monotonic()
        path, info = dl.download_video(url, str(tmp_path / "out_vid"))
        elapsed_vid = time.monotonic() - t0
        t.join(timeout=1.0)

        assert path is None and info is None
        assert dl.cancelled is True
        assert elapsed_vid <= 12.0, f"D1 video cancel took {elapsed_vid:.2f}s (> 12s)"

        # Subcase B: playlist resolution via InputResolutionService cancelled after 0.5 s
        from app.input_resolution import InputResolutionService

        svc = InputResolutionService(default_timeout_seconds=30.0)
        pl_url = f"http://127.0.0.1:{port}/playlist"
        t0_pl = time.monotonic()
        handle = svc.submit([pl_url], expand_external=True)
        time.sleep(0.5)
        handle.cancel()
        res = handle.wait(timeout=12.0)
        elapsed_pl = time.monotonic() - t0_pl

        assert res.status == "cancelled"
        assert elapsed_pl <= 12.0, f"D1 playlist cancel took {elapsed_pl:.2f}s (> 12s)"
    finally:
        close_srv()


def test_defect_d2_cross_process_cancel_reaches_running_executor(iso_db):
    """D2: Cancel request written directly to SQLite (simulating another process)
    must reach the running executor within <= 12 s and abort the job."""
    from app import jobs as jobs_mod
    from database import cancel_job_atomic

    started = threading.Event()
    saw_cancel = threading.Event()

    def slow_proc(job):
        # Register a real child process in this job so cancel_watcher kills it too
        from utils.runtime_stats import register_child, unregister_child

        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=(os.name != "nt"),
        )
        register_child(proc)
        started.set()
        try:
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    saw_cancel.set()
                    return {"status": "cancelled", "expanded_count": 1}
                time.sleep(0.05)
            return {"status": "done", "expanded_count": 1}
        finally:
            unregister_child(proc)
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    jobs_mod.set_process_function(slow_proc)
    jid = jobs_mod.create_job(url="https://example.com/d2", auto_start=True)
    assert started.wait(timeout=5.0), "Job did not start"

    # Simulate ANOTHER process writing cancel_requested_at directly to SQLite
    t0 = time.monotonic()
    prev = cancel_job_atomic(jid, finished_at=datetime.now())
    assert prev == "running"

    final = jobs_mod.wait_job(jid, timeout=12.0)
    elapsed = time.monotonic() - t0

    assert final.status == "cancelled"
    assert saw_cancel.is_set()
    assert elapsed <= 12.0, f"D2 cross-process cancel took {elapsed:.2f}s"


def test_defect_d3_dead_executor_recovery_kills_active_child_group_before_releasing(iso_db):
    """D3: When an executor process dies leaving a live subprocess group,
    fail_orphan_running_jobs must terminate the child group BEFORE releasing the turn."""
    from database import claim_next_queued_job, fail_orphan_running_jobs, get_job_row, insert_job

    # Spawn a real child in its own process group (simulating an orphaned ffmpeg/whisper/yt-dlp)
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=(os.name != "nt"),
    )
    try:
        # Read child's actual start token using the Linux /proc stat convention
        stat_txt = Path(f"/proc/{child.pid}/stat").read_text(encoding="utf-8", errors="replace")
        rparen = stat_txt.rfind(")")
        start_ticks = stat_txt[rparen + 2 :].split()[19]
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        child_token = f"linux:{boot_id}:{start_ticks}"

        insert_job("d3-orphan", "url", "https://example.com/d3", status="queued")
        assert claim_next_queued_job(worker_id="dead-w", executor_pid=999998, executor_started_at="linux:dead:1") == "d3-orphan"

        conn = sqlite3.connect(str(Config().db_path))
        old_hb = (datetime.now() - timedelta(seconds=600)).strftime("%Y-%m-%d %H:%M:%S")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        if "child_pid" in cols:
            conn.execute(
                "UPDATE jobs SET heartbeat_at = ?, child_pid = ?, child_started_at = ? WHERE id = 'd3-orphan'",
                (old_hb, child.pid, child_token),
            )
        else:
            conn.execute("UPDATE jobs SET heartbeat_at = ? WHERE id = 'd3-orphan'", (old_hb,))
        conn.commit()
        conn.close()

        recovered = fail_orphan_running_jobs(stale_after_seconds=60)
        assert _wait_pid_dead(child.pid, timeout=3.0), "D3: Child subprocess survived orphan recovery!"
        assert recovered == ["d3-orphan"]
        row = get_job_row("d3-orphan")
        assert row[1] == "failed"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_defect_d4_finalize_job_refuses_lost_owner(iso_db):
    """D4: finalize_job must verify executor ownership; if another executor took over,
    the lost executor must NOT overwrite status='done'."""
    from database import claim_next_queued_job, finalize_job, get_job_row, insert_job

    insert_job("d4-job", "url", "https://example.com/d4", status="queued")
    assert claim_next_queued_job(
        worker_id="owner-A", executor_pid=11111, executor_started_at="linux:b:111"
    ) == "d4-job"

    # Simulate another executor B taking ownership of the row
    conn = sqlite3.connect(str(Config().db_path))
    conn.execute(
        "UPDATE jobs SET worker_id = 'owner-B', executor_pid = 22222, executor_started_at = 'linux:b:222' WHERE id = 'd4-job'"
    )
    conn.commit()
    conn.close()

    # Old owner A attempts to finalize as 'done'
    import inspect

    sig = inspect.signature(finalize_job)
    kwargs = {}
    if "executor_pid" in sig.parameters:
        kwargs["executor_pid"] = 11111
        kwargs["executor_started_at"] = "linux:b:111"

    changed = finalize_job(
        "d4-job",
        target_status="done",
        finished_at=datetime.now(),
        final_log_line="Job finished: done",
        **kwargs,
    )
    row = get_job_row("d4-job")
    assert not changed, "D4: finalize_job allowed lost owner to modify row!"
    assert row[1] == "running", f"D4: Lost owner overwrote status to {row[1]!r}"


def test_defect_d5_stop_child_kills_process_group_including_grandchild_ignoring_sigterm(tmp_path):
    """D5: stop_child must kill the entire process group, including a grandchild
    that ignores SIGTERM."""
    from utils.runtime_stats import stop_child

    gc_pid_file = tmp_path / "grandchild.pid"
    child_code = f"""
import os, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
gc = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
with open({str(gc_pid_file)!r}, "w") as f:
    f.write(str(gc.pid))
time.sleep(60)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code],
        start_new_session=(os.name != "nt"),
    )
    gc_pid = None
    try:
        deadline = time.monotonic() + 5.0
        while not gc_pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert gc_pid_file.exists(), "Grandchild PID file not created"
        gc_pid = int(gc_pid_file.read_text().strip())
        assert _is_pid_alive(gc_pid)

        t0 = time.monotonic()
        stop_child(proc)
        elapsed = time.monotonic() - t0

        assert elapsed <= 6.0
        assert _wait_pid_dead(proc.pid, timeout=2.0), "Child still alive"
        assert _wait_pid_dead(gc_pid, timeout=2.0), "D5: Grandchild survived stop_child!"
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait()
        if gc_pid and _is_pid_alive(gc_pid):
            try:
                os.kill(gc_pid, signal.SIGKILL)
            except OSError:
                pass


# ===========================================================================
# CONTRACT TESTS (QT-02C sections 5.1 – 5.7)
# ===========================================================================


def test_contract_dead_group_leader_with_surviving_member_killed(tmp_path):
    """When the group leader exits immediately after spawning a member in the same PGID,
    terminate_process_group_verified must still find and kill the surviving member."""
    from utils.runtime_stats import (
        get_process_start_token,
        terminate_process_group_verified,
    )

    member_file = tmp_path / "member.pid"
    leader_code = f"""
import subprocess, sys
m = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
with open({str(member_file)!r}, "w") as f:
    f.write(str(m.pid))
"""
    leader = subprocess.Popen(
        [sys.executable, "-c", leader_code],
        start_new_session=(os.name != "nt"),
    )
    leader_pid = leader.pid
    leader_token = get_process_start_token(leader_pid)
    leader.wait(timeout=5.0)  # Leader is now DEAD

    member_pid = int(member_file.read_text().strip())
    try:
        assert _is_pid_alive(member_pid)
        ok = terminate_process_group_verified(leader_pid, leader_token, timeout=5.0)
        assert ok is True
        assert _wait_pid_dead(member_pid, timeout=2.0), "Surviving group member was not killed"
    finally:
        if _is_pid_alive(member_pid):
            try:
                os.kill(member_pid, signal.SIGKILL)
            except OSError:
                pass


def test_contract_sigstop_executor_not_released_and_stalled_force_terminated(iso_db):
    """An alive executor paused with SIGSTOP past lease expiry is NOT released automatically,
    is reported by list_stalled_jobs ('sem resposta há N min'), and can be force-terminated."""
    from app import jobs as jobs_mod
    from database import claim_next_queued_job, get_job_row, insert_job
    from utils.runtime_stats import get_process_start_token

    stalled_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=(os.name != "nt"),
    )
    try:
        token = get_process_start_token(stalled_proc.pid)
        os.kill(stalled_proc.pid, signal.SIGSTOP)

        insert_job("stalled-1", "url", "https://example.com/stalled", status="queued")
        assert claim_next_queued_job(
            worker_id="w-stall",
            executor_pid=stalled_proc.pid,
            executor_started_at=token,
        ) == "stalled-1"

        conn = sqlite3.connect(str(Config().db_path))
        old_hb = (datetime.now() - timedelta(seconds=300)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("UPDATE jobs SET heartbeat_at = ? WHERE id = 'stalled-1'", (old_hb,))
        conn.commit()
        conn.close()

        # Automatic recovery MUST NOT release an alive executor
        assert jobs_mod.reconcile_jobs_on_startup(stale_after_seconds=60) == []
        assert get_job_row("stalled-1")[1] == "running"

        # Stalled listing exposes "sem resposta há N min"
        stalled_list = jobs_mod.list_stalled_jobs(stale_after_seconds=60)
        assert len(stalled_list) == 1
        assert stalled_list[0]["id"] == "stalled-1"
        assert "sem resposta há" in stalled_list[0]["message"]

        # Explicit user action force-terminates stalled executor and releases turn
        assert jobs_mod.terminate_stalled_job("stalled-1", timeout=5.0) is True
        stalled_proc.wait(timeout=3.0)
        assert _wait_pid_dead(stalled_proc.pid, timeout=2.0)
        assert get_job_row("stalled-1")[1] == "failed"
    finally:
        if stalled_proc.poll() is None:
            try:
                os.kill(stalled_proc.pid, signal.SIGKILL)
            except OSError:
                pass
            stalled_proc.wait()


def test_contract_reused_pid_with_different_start_token_never_signaled():
    """PID + start token mismatch must treat process as already terminated without signaling it."""
    from utils.runtime_stats import terminate_process_group_verified

    innocent = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=(os.name != "nt"),
    )
    try:
        # Wrong start token simulates PID reuse by another unrelated process
        ok = terminate_process_group_verified(innocent.pid, "linux:wrong-boot-id:999999999", timeout=2.0)
        assert ok is True
        time.sleep(0.15)
        assert innocent.poll() is None, "Innocent process with mismatched start token was signaled!"
    finally:
        innocent.kill()
        innocent.wait()


def test_contract_locally_lost_execution_recovered_without_app_restart(iso_db):
    """A running job owned by THIS process whose thread is gone (not in active_local_job_ids)
    is recovered immediately without waiting for app exit, while an active local job is untouched."""
    from app import jobs as jobs_mod
    from database import claim_next_queued_job, get_job_row, get_process_identity, insert_job

    my_pid, my_started = get_process_identity()
    cur_wid = jobs_mod._current_worker_id()

    insert_job("lost-local", "url", "https://example.com/lost", status="queued")
    assert claim_next_queued_job(
        worker_id=cur_wid, executor_pid=my_pid, executor_started_at=my_started
    ) == "lost-local"

    # While active in _active_local_job_ids -> NOT recovered
    with jobs_mod._lock:
        jobs_mod._active_local_job_ids.add("lost-local")
    try:
        assert jobs_mod.reconcile_jobs_on_startup(stale_after_seconds=120) == []
        assert get_job_row("lost-local")[1] == "running"
    finally:
        with jobs_mod._lock:
            jobs_mod._active_local_job_ids.discard("lost-local")

    # Once thread is gone (not in _active_local_job_ids) -> recovered immediately even with fresh heartbeat!
    recovered = jobs_mod.reconcile_jobs_on_startup(stale_after_seconds=120)
    assert recovered == ["lost-local"]
    assert get_job_row("lost-local")[1] == "failed"


def test_contract_lost_owner_blocked_from_writing_transcription_history_progress_status(iso_db):
    """A lost executor cannot write transcription text, history, heartbeat/progress, or final status."""
    from database import (
        JobOwnershipLostError,
        add_history,
        add_video,
        claim_next_queued_job,
        finalize_job,
        insert_job,
        save_transcription,
        touch_job_heartbeat,
    )

    vid = add_video("https://example.com/own", title="own")
    insert_job("own-job", "url", "https://example.com/own", status="queued")
    assert claim_next_queued_job(
        worker_id="w-new", executor_pid=22222, executor_started_at="linux:b:222"
    ) == "own-job"

    # Lost owner (11111) attempts every write:
    with pytest.raises(JobOwnershipLostError):
        save_transcription(
            vid,
            "stolen text",
            owner_job_id="own-job",
            owner_executor_pid=11111,
            owner_executor_started_at="linux:b:111",
        )
    with pytest.raises(JobOwnershipLostError):
        add_history(
            vid,
            "sucesso",
            owner_job_id="own-job",
            owner_executor_pid=11111,
            owner_executor_started_at="linux:b:111",
        )
    assert touch_job_heartbeat(
        "own-job",
        "w-new",
        progress_json='{"stage":"transcription","percent":99}',
        executor_pid=11111,
        executor_started_at="linux:b:111",
    ) is False
    assert finalize_job(
        "own-job",
        target_status="done",
        finished_at=datetime.now(),
        executor_pid=11111,
        executor_started_at="linux:b:111",
    ) is None


def test_contract_cookies_absent_from_argv_logs_db_and_errors(iso_db):
    """Cookies file path and secret token must NEVER appear in subprocess argv, logs, DB, or errors."""
    from core.downloader import Downloader
    from core.download_process import sanitize_cookies_text

    tmp_path, _iso = iso_db
    secret_name = "super_secret_cookies_xyz987.txt"
    cookies_file = tmp_path / secret_name
    cookies_file.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tSECRET_TOKEN_999\n", encoding="utf-8")

    # 1. Verify sanitize_cookies_text strips both full path and basename
    cleaned = sanitize_cookies_text(f"Error reading {cookies_file} ({secret_name})", str(cookies_file))
    assert secret_name not in cleaned
    assert str(cookies_file) not in cleaned

    # 2. Run a real failing download with cookies and inspect logs & last_error
    logs = []
    dl = Downloader(logger=logs.append)
    path, info = dl.download_video(
        "http://127.0.0.1:1/nonexistent_cookie_test",
        str(tmp_path / "out_ck"),
        cookies_path=str(cookies_file),
    )
    assert path is None and info is None
    joined_logs = "\n".join(logs)
    assert secret_name not in joined_logs
    assert str(cookies_file) not in joined_logs
    assert secret_name not in (dl.last_error or "")
    assert str(cookies_file) not in (dl.last_error or "")

    # 3. Verify StreamingDownloader._build_ytdlp_command never puts --cookies on argv
    from core.streaming_downloader import StreamingDownloader

    cmd = StreamingDownloader()._build_ytdlp_command(
        "https://www.youtube.com/watch?v=abc", str(cookies_file)
    )
    assert "--cookies" not in cmd
    assert all(secret_name not in arg for arg in cmd)


def test_contract_download_subprocess_invalid_large_output_and_sudden_death(monkeypatch):
    """Malformed JSON lines, large stdout output, and sudden child exit (os._exit(9))
    produce a clean DownloadSubprocessError without hanging or crashing."""
    from core import download_process as dp

    orig_popen = dp.subprocess.Popen

    # Subcase A: malformed non-JSON lines + large output + valid final result
    def popen_noisy(cmd, **kwargs):
        script = (
            "import sys, json\n"
            "sys.stdin.buffer.readline()\n"
            "sys.stdout.write('NOT-JSON ' + 'X'*50000 + '\\n')\n"
            "sys.stdout.write(json.dumps({'type':'result','ok':True,'info':{'id':'noisy_ok'}}) + '\\n')\n"
            "sys.stdout.flush()\n"
        )
        return orig_popen([sys.executable, "-c", script], **{k: v for k, v in kwargs.items() if k != "cwd"})

    monkeypatch.setattr(dp.subprocess, "Popen", popen_noisy)
    info = dp.run_ytdlp_subprocess("extract_info", "https://example.com/n", {}, record_in_db=False)
    assert info == {"id": "noisy_ok"}

    # Subcase B: sudden child death without emitting result or error
    def popen_crash(cmd, **kwargs):
        script = "import os, sys; sys.stdin.buffer.readline(); sys.stderr.write('boom\\n'); sys.stderr.flush(); os._exit(9)\n"
        return orig_popen([sys.executable, "-c", script], **{k: v for k, v in kwargs.items() if k != "cwd"})

    monkeypatch.setattr(dp.subprocess, "Popen", popen_crash)
    with pytest.raises(dp.DownloadSubprocessError) as exc_info:
        dp.run_ytdlp_subprocess("extract_info", "https://example.com/c", {}, record_in_db=False)
    assert "9" in str(exc_info.value)


def test_contract_whisper_help_cancelable_via_popen(tmp_path):
    """Hanging whisper-cli -h is interrupted immediately when cancel_check becomes True."""
    from core.transcriber import Transcriber

    fake_cli = tmp_path / "slow_whisper_cli.py"
    fake_cli.write_text(f"#!{sys.executable}\nimport time; time.sleep(30)\n", encoding="utf-8")
    fake_cli.chmod(0o755)

    cancel_ev = threading.Event()
    tr = Transcriber(cli_path=str(fake_cli), cancel_check_callback=cancel_ev.is_set)
    Transcriber._cli_help_cache.pop(str(fake_cli), None)

    def _cancel_soon():
        time.sleep(0.2)
        cancel_ev.set()

    t = threading.Thread(target=_cancel_soon, daemon=True)
    t.start()
    t0 = time.monotonic()
    out = tr._get_cli_help()
    elapsed = time.monotonic() - t0
    t.join(timeout=1.0)

    assert out == ""
    assert elapsed < 2.0, f"whisper-cli -h cancel took {elapsed:.2f}s"


def test_contract_schema_v4_to_v5_migration_columns_and_min_writer(iso_db):
    """Migrating a v4 database to v5 adds child_pid/child_started_at, raises min_writer_schema to 5,
    and creates exactly one pre-migration backup."""
    import database

    _tmp, iso = iso_db
    db_path = Path(Config().db_path)

    # Downgrade DB to a clean v4 snapshot (remove child_pid/child_started_at via table rebuild)
    conn = sqlite3.connect(str(db_path))
    cols = [r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()]
    assert "child_pid" in cols and "child_started_at" in cols
    v4_cols = [c for c in cols if c not in ("child_pid", "child_started_at")]
    col_defs = ", ".join(f"{c} TEXT" for c in v4_cols)
    conn.execute("DROP TABLE jobs")
    conn.execute(f"CREATE TABLE jobs ({col_defs})")
    conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES ('min_writer_schema', '4')")
    conn.execute("PRAGMA user_version = 4")
    conn.commit()
    conn.close()

    database._db_initialized_path = None
    ver = init_database()
    assert ver == database.SCHEMA_VERSION

    conn = sqlite3.connect(str(db_path))
    cols_after = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    mws = int(conn.execute("SELECT value FROM app_meta WHERE key = 'min_writer_schema'").fetchone()[0])
    conn.close()

    assert {"child_pid", "child_started_at"}.issubset(cols_after)
    assert mws == database.SCHEMA_VERSION
    backups = list((iso / "backups").glob(f"pre-migration-v4-to-v{database.SCHEMA_VERSION}-*.db"))
    assert len(backups) == 1


# ===========================================================================
# EV-884 REVIEW FIX TESTS (3.1, 3.2, 3.3, 3.5, 3.6)
# ===========================================================================


@pytest.mark.parametrize("fake_os,token", [
    ("Darwin", "darwin:Thu Dec 17 10:00:00 2026"),
    ("Windows", "windows:133500000000000000"),
])
def test_defect_r2_31_non_linux_unverifiable_identity_fails_closed_no_signal_and_logs(
    iso_db, monkeypatch, fake_os, token
):
    """EV-884 #3.1: Outside Linux, when process identity cannot be verified, recovery MUST fail
    closed: send ZERO signals, do NOT release the turn, and record the reason in job log."""
    import platform
    from database import claim_next_queued_job, fail_orphan_running_jobs, get_job_row, insert_job
    from utils import runtime_stats as rs

    monkeypatch.setattr(platform, "system", lambda: fake_os)
    monkeypatch.setattr(rs.platform, "system", lambda: fake_os)
    # Simulate unreadable/unverifiable identity on both macOS and Windows
    if hasattr(rs, "_read_darwin_proc_state_and_lstart"):
        monkeypatch.setattr(rs, "_read_darwin_proc_state_and_lstart", lambda _pid: (None, None))
    if hasattr(rs, "_read_windows_proc_creation_time"):
        monkeypatch.setattr(rs, "_read_windows_proc_creation_time", lambda _pid: (None, None))
    if hasattr(rs, "_list_darwin_group_member_pids"):
        monkeypatch.setattr(rs, "_list_darwin_group_member_pids", lambda _pgid: None)

    signals_sent = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signals_sent.append(("kill", pid, sig)))
    if hasattr(os, "killpg"):
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals_sent.append(("killpg", pgid, sig)))

    # get_process_start_token must NEVER return a PID-only token like "windows:<pid>"
    assert rs.get_process_start_token(42424) is None

    # terminate_process_group_verified must fail closed (False) and send 0 signals
    assert rs.terminate_process_group_verified(42424, token, timeout=0.6) is False
    assert signals_sent == []

    # fail_orphan_running_jobs must NOT release the turn and MUST log the reason
    insert_job("nonlin-job", "url", "https://example.com/nl", status="queued")
    assert claim_next_queued_job(
        worker_id="dead-nl", executor_pid=999997, executor_started_at="linux:dead:1"
    ) == "nonlin-job"
    conn = sqlite3.connect(str(Config().db_path))
    old_hb = (datetime.now() - timedelta(seconds=600)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE jobs SET heartbeat_at = ?, child_pid = ?, child_started_at = ? WHERE id = 'nonlin-job'",
        (old_hb, 42424, token),
    )
    conn.commit()
    conn.close()

    # Force executor dead so only child verification decides recovery
    import database as db_mod
    monkeypatch.setattr(db_mod, "is_executor_alive", lambda _p, _s: False)

    recovered = fail_orphan_running_jobs(stale_after_seconds=60, child_terminate_timeout=0.6)
    assert recovered == [], "Fail-closed violated: turn released with unverifiable child!"
    assert signals_sent == []
    from app.jobs import get_job
    j = get_job("nonlin-job")
    assert j is not None and j.status == "running"
    assert "não foi possível confirmar" in (j.log_tail or "").lower()


@pytest.mark.parametrize("fake_os,token", [
    ("Darwin", "darwin:Thu Dec 17 10:00:00 2026"),
    ("Windows", "windows:133500000000000000"),
])
def test_control_r2_31_non_linux_verified_identity_signals_and_releases(monkeypatch, fake_os, token):
    """Control #3.1: When macOS/Windows identity IS verified and process exits after signal,
    terminate_process_group_verified signals and returns True."""
    import platform
    from utils import runtime_stats as rs

    monkeypatch.setattr(platform, "system", lambda: fake_os)
    monkeypatch.setattr(rs.platform, "system", lambda: fake_os)

    state = {"alive": True}
    signals_sent = []

    def fake_signal(pid, sig):
        signals_sent.append((pid, sig))
        state["alive"] = False

    monkeypatch.setattr(os, "kill", fake_signal)
    if hasattr(os, "killpg"):
        monkeypatch.setattr(os, "killpg", fake_signal)

    if fake_os == "Darwin":
        monkeypatch.setattr(
            rs,
            "_read_darwin_proc_state_and_lstart",
            lambda _pid: ("S", "Thu Dec 17 10:00:00 2026") if state["alive"] else ("DEAD", None),
        )
        monkeypatch.setattr(rs, "_list_darwin_group_member_pids", lambda _pgid: [51515] if state["alive"] else [])
    else:
        monkeypatch.setattr(
            rs,
            "_read_windows_proc_creation_time",
            lambda _pid: (True, "133500000000000000") if state["alive"] else (False, None),
        )

    assert rs.terminate_process_group_verified(51515, token, timeout=1.0) is True
    assert len(signals_sent) >= 1


def test_defect_r2_32_playlist_entry_thumbnails_preserved_through_sanitize_and_resolver(monkeypatch):
    """EV-884 #3.2: Flat YouTube playlist entries with only 'thumbnails' (no 'thumbnail')
    must survive _sanitize_info_dict and populate thumbnail_url in expand_playlist_entries_with_metadata."""
    from core.download_process import _sanitize_info_dict
    from core.url_resolver import expand_playlist_entries_with_metadata

    raw_info = {
        "id": "PL123",
        "_type": "playlist",
        "entries": [
            {
                "id": "vidA1234567",
                "title": "Video A",
                "uploader": "Channel A",
                "duration": 120,
                "thumbnails": [
                    {"url": "https://i.ytimg.com/vi/vidA1234567/hqdefault.jpg", "width": 480, "height": 360},
                    {"url": "https://i.ytimg.com/vi/vidA1234567/maxres.jpg", "width": 1280, "height": 720},
                ],
            }
        ],
    }

    sanitized = _sanitize_info_dict(raw_info)
    assert sanitized["entries"][0].get("thumbnails") == [
        {"url": "https://i.ytimg.com/vi/vidA1234567/hqdefault.jpg"}
    ]

    monkeypatch.setattr(
        "core.download_process.run_ytdlp_subprocess",
        lambda *a, **k: sanitized,
    )
    items = expand_playlist_entries_with_metadata("https://www.youtube.com/playlist?list=PL123")
    assert len(items) == 1
    assert items[0].get("thumbnail_url") == "https://i.ytimg.com/vi/vidA1234567/hqdefault.jpg"
    assert items[0].get("title") == "Video A"
    assert items[0].get("channel") == "Channel A"
    assert items[0].get("duration") == 120.0


def test_defect_r2_33b_stalled_non_leader_executor_terminated_and_group_sibling_untouched(iso_db, tmp_path):
    """EV-884 #3.3b: force_terminate_stalled_job must terminate a non-leader executor by its
    single PID ONLY (never killpg on executor_pid), leaving the group leader/sibling untouched,
    and never signaling a reused PID."""
    from database import claim_next_queued_job, force_terminate_stalled_job, get_job_row, insert_job
    from utils.runtime_stats import get_process_start_token

    exec_pid_file = tmp_path / "exec_child.pid"
    # Spawn a group leader ("sibling app") that starts a non-leader child ("stalled executor")
    # in the SAME process group.
    leader_code = f"""
import subprocess, sys, time
c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
with open({str(exec_pid_file)!r}, "w") as f:
    f.write(str(c.pid))
time.sleep(60)
"""
    sibling_leader = subprocess.Popen(
        [sys.executable, "-c", leader_code],
        start_new_session=(os.name != "nt"),
    )
    exec_pid = None
    try:
        deadline = time.monotonic() + 5.0
        while not exec_pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert exec_pid_file.exists()
        exec_pid = int(exec_pid_file.read_text().strip())
        assert exec_pid != sibling_leader.pid
        assert os.getpgid(exec_pid) == sibling_leader.pid

        exec_token = get_process_start_token(exec_pid)
        assert exec_token

        insert_job("nonleader-stall", "url", "https://example.com/nl-stall", status="queued")
        assert claim_next_queued_job(
            worker_id="w-nonleader",
            executor_pid=exec_pid,
            executor_started_at=exec_token,
        ) == "nonleader-stall"

        ok = force_terminate_stalled_job("nonleader-stall", timeout=5.0)
        assert ok is True, "Non-leader stalled executor was not terminated!"
        assert _wait_pid_dead(exec_pid, timeout=2.0), "Non-leader executor still alive!"
        time.sleep(0.2)
        assert sibling_leader.poll() is None, "Group leader/sibling was killed by killpg on executor_pid!"
        assert get_job_row("nonleader-stall")[1] == "failed"

        # Reused PID (wrong start token) must NEVER be signaled
        insert_job("reused-stall", "url", "https://example.com/reused", status="queued")
        assert claim_next_queued_job(
            worker_id="w-reused",
            executor_pid=sibling_leader.pid,
            executor_started_at="linux:wrong-boot:999999",
        ) == "reused-stall"
        assert force_terminate_stalled_job("reused-stall", timeout=2.0) is True
        time.sleep(0.15)
        assert sibling_leader.poll() is None, "Innocent process with mismatched token was signaled!"
    finally:
        if sibling_leader.poll() is None:
            try:
                os.killpg(sibling_leader.pid, signal.SIGKILL)
            except OSError:
                sibling_leader.kill()
            sibling_leader.wait()


def test_defect_r2_33a_tk_displays_stalled_banner_and_terminates_without_blocking(iso_db, monkeypatch):
    """EV-884 #3.3a: Real Tk UI shows 'sem resposta há N min' banner and 'Encerrar' action
    for a stalled live executor without querying DB or blocking on the Tk thread."""
    import tkinter as tk
    from app import jobs as jobs_mod
    from database import claim_next_queued_job, get_job_row, insert_job
    from gui.app import YouTubeTranscriberApp
    from utils.runtime_stats import get_process_start_token

    stalled_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=(os.name != "nt"),
    )
    try:
        tok = get_process_start_token(stalled_proc.pid)
        os.kill(stalled_proc.pid, signal.SIGSTOP)

        insert_job("tk-stalled", "url", "https://example.com/tk-stall", status="queued")
        assert claim_next_queued_job(
            worker_id="w-tk-stall", executor_pid=stalled_proc.pid, executor_started_at=tok
        ) == "tk-stalled"
        conn = sqlite3.connect(str(Config().db_path))
        old_hb = (datetime.now() - timedelta(seconds=300)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("UPDATE jobs SET heartbeat_at = ? WHERE id = 'tk-stalled'", (old_hb,))
        conn.commit()
        conn.close()

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            pytest.skip(f"Tk display unavailable: {exc}")

        app = YouTubeTranscriberApp(root)
        try:
            assert hasattr(app, "_stalled_banner"), "Tk UI has no stalled banner!"
            deadline = time.monotonic() + 5.0
            while not getattr(app, "_stalled_banner_visible", False) and time.monotonic() < deadline:
                root.update()
                time.sleep(0.02)
            assert app._stalled_banner_visible is True
            lbl_text = app._stalled_label.cget("text")
            assert "sem resposta há" in lbl_text

            # Click 'Encerrar' with user confirmation -> terminates in background without blocking Tk
            monkeypatch.setattr("gui.app.messagebox.askyesno", lambda *a, **k: True)
            app._on_terminate_stalled_clicked()
            deadline = time.monotonic() + 6.0
            while getattr(app, "_stalled_banner_visible", False) and time.monotonic() < deadline:
                root.update()
                time.sleep(0.02)
            stalled_proc.wait(timeout=3.0)
            assert app._stalled_banner_visible is False
            assert get_job_row("tk-stalled")[1] == "failed"
        finally:
            app._begin_shutdown()
            jobs_mod.stop_worker_loop(timeout=2.0)
            root.destroy()
    finally:
        if stalled_proc.poll() is None:
            try:
                os.kill(stalled_proc.pid, signal.SIGKILL)
            except OSError:
                pass
            stalled_proc.wait()


def test_defect_r2_35_before_download_emits_ext_and_hq_keep_archive_counts_bytes(iso_db, tmp_path):
    """EV-884 #3.5: Subprocess before_download must emit 'ext' and 'incomplete' so
    outputs.watch tracks {id}.{ext} and HQ audio with keep_archive=True counts archived bytes."""
    from core.downloader import Downloader
    from tests.test_audio_pipeline_failures import _make_noise_m4a, _start_http_server
    from utils.runtime_stats import GeneratedFiles

    srv_dir = tmp_path / "srv"
    out_dir = tmp_path / "out"
    srv_dir.mkdir()
    out_dir.mkdir()
    m4a = _make_noise_m4a(srv_dir / "hq_track.m4a", faststart=True, duration_sec=2)
    expected_m4a_size = m4a.stat().st_size
    assert expected_m4a_size > 1024

    srv, port = _start_http_server(srv_dir)
    try:
        outputs = GeneratedFiles()
        dl = Downloader()
        dl.outputs = outputs
        wav_path, info = dl.download_audio(
            f"http://127.0.0.1:{port}/hq_track.m4a",
            str(out_dir),
            ffmpeg_path="ffmpeg",
            best_quality=True,
            keep_archive=True,
        )
        assert wav_path is not None and info is not None
        assert dl.last_archive_audio_path and Path(dl.last_archive_audio_path).exists()
        # Because before_download emitted ext='m4a' and incomplete=False, outputs.watch
        # observed the archived .m4a file so retain(..., created=False) accepts and counts its bytes!
        outputs.retain(dl.last_archive_audio_path)
        watched_bytes = outputs.total()
        assert watched_bytes >= expected_m4a_size, (
            f"Archived HQ audio bytes not counted by outputs.watch: "
            f"watched={watched_bytes}, m4a={expected_m4a_size}"
        )
    finally:
        srv.shutdown()
        srv.server_close()


def test_control_r2_36_streaming_uses_process_group_not_preexec_fn(tmp_path):
    """Control #3.6: StreamingDownloader uses process_group= (not preexec_fn) and keeps
    yt-dlp and ffmpeg in the same process group."""
    src = Path("core/streaming_downloader.py").read_text(encoding="utf-8")
    assert "preexec_fn=" not in src
    assert 'ffmpeg_pg_kwargs["process_group"] = ytdlp_process.pid' in src


def test_control_r3_36_streaming_ffmpeg_in_ytdlp_process_group(tmp_path, monkeypatch):
    """Control #3.6 (runtime): During a real streaming download with a local HTTP server,
    ffmpeg and yt-dlp share the exact same os.getpgid, distinct from the test process group."""
    if os.name == "nt":
        pytest.skip("POSIX process groups only")

    import shutil
    from core import streaming_downloader as sd_mod
    from core.streaming_downloader import StreamingDownloader
    from tests.test_audio_pipeline_failures import (
        _make_noise_m4a,
        _repack_faststart,
        _start_http_server,
    )

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        pytest.skip("ffmpeg not available")

    srv_dir = tmp_path / "srv_pg"
    out_dir = tmp_path / "out_pg"
    srv_dir.mkdir()
    out_dir.mkdir()
    raw = _make_noise_m4a(srv_dir / "raw.m4a", faststart=False, duration_sec=3)
    _repack_faststart(raw, srv_dir / "stream_pg.m4a")

    my_pgid = os.getpgrp()
    observed = {}
    orig_start_ytdlp = sd_mod.start_streaming_ytdlp_subprocess
    orig_popen = sd_mod.subprocess.Popen

    def spy_start_ytdlp(*args, **kwargs):
        proc = orig_start_ytdlp(*args, **kwargs)
        if proc is not None:
            observed["ytdlp_pid"] = proc.pid
            try:
                observed["ytdlp_pgid"] = os.getpgid(proc.pid)
            except OSError:
                observed["ytdlp_pgid"] = None
        return proc

    def spy_popen(cmd, *args, **kwargs):
        proc = orig_popen(cmd, *args, **kwargs)
        if isinstance(cmd, (list, tuple)) and cmd and "ffmpeg" in str(cmd[0]).lower():
            observed["ffmpeg_pid"] = proc.pid
            observed["ffmpeg_pg_kwarg"] = kwargs.get("process_group")
            try:
                observed["ffmpeg_pgid"] = os.getpgid(proc.pid)
            except OSError:
                observed["ffmpeg_pgid"] = None
        return proc

    monkeypatch.setattr(sd_mod, "start_streaming_ytdlp_subprocess", spy_start_ytdlp)
    monkeypatch.setattr(sd_mod.subprocess, "Popen", spy_popen)

    srv, port = _start_http_server(srv_dir, chunk_size=8192, delay_s=0.02)
    try:
        sd = StreamingDownloader()
        wav_path, info = sd.download_and_convert_streaming(
            f"http://127.0.0.1:{port}/stream_pg.m4a",
            str(out_dir),
            ffmpeg_path=ffmpeg_bin,
        )
        assert wav_path is not None and info is not None
        assert observed.get("ytdlp_pid") and observed.get("ffmpeg_pid")
        assert observed["ytdlp_pgid"] == observed["ytdlp_pid"]
        assert observed["ffmpeg_pgid"] == observed["ytdlp_pgid"]
        assert observed["ffmpeg_pgid"] != my_pgid
    finally:
        srv.shutdown()
        srv.server_close()
