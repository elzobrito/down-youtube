"""QT-02A tests: 8-process atomic claim contention (V-11), partial unique index,
cross-process cancel_requested_at, SIGSTOP/dead/reused-PID recovery, and maintenance lock."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import app.jobs as jobs_mod
import database
from config import Config
from database import (
    ActiveWorkError,
    claim_next_queued_job,
    fail_orphan_running_jobs,
    finalize_job,
    init_database,
    insert_job,
    restore_database_guarded,
    update_job_fields,
)
from utils.backup import backup_database

DATA_DIR_ENV_VAR = "YT_TRANSCRIBER_DATA_DIR"


REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    iso = tmp_path / "iso_claim"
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


def test_defect_eight_processes_40_rounds_never_more_than_one_running_and_index_rejects_second(
    isolated_env,
):
    """V-11: Eight synchronized OS processes racing to claim across 40 rounds must NEVER
    produce more than 1 running job, and the partial unique index rejects a second running row."""
    _tmp, iso = isolated_env

    # 1. Partial unique index rejects a second running row directly in SQLite
    insert_job("idx-1", "local", "/tmp/1.wav", status="queued")
    insert_job("idx-2", "local", "/tmp/2.wav", status="queued")
    update_job_fields("idx-1", status="running")
    with pytest.raises(sqlite3.IntegrityError):
        update_job_fields("idx-2", status="running")
    update_job_fields("idx-1", status="done")
    update_job_fields("idx-2", status="done")

    # 2. Eight synchronized processes across 40 rounds
    rounds = 40
    n_procs = 8
    worker_script = (
        "import os, sys, time, json\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from database import claim_next_queued_job\n"
        "rounds = int(sys.argv[2])\n"
        "sync_dir = Path(sys.argv[3])\n"
        "idx = int(sys.argv[4])\n"
        "claimed = []\n"
        "for r in range(rounds):\n"
        "    ready = sync_dir / f'ready_{r}_{idx}'\n"
        "    ready.write_text('1')\n"
        "    go = sync_dir / f'go_{r}'\n"
        "    while not go.exists():\n"
        "        time.sleep(0.001)\n"
        "    jid = claim_next_queued_job(worker_id=f'p-{idx}-r-{r}')\n"
        "    if jid:\n"
        "        claimed.append((r, jid))\n"
        "    (sync_dir / f'done_{r}_{idx}').write_text('1')\n"
        "print(json.dumps(claimed))\n"
    )

    sync_dir = iso / "sync_8p"
    sync_dir.mkdir()
    env = os.environ.copy()
    env[DATA_DIR_ENV_VAR] = str(iso)

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_script, str(REPO_ROOT), str(rounds), str(sync_dir), str(i)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(n_procs)
    ]

    max_running_observed = 0
    try:
        for r in range(rounds):
            insert_job(f"race-r{r}-a", "local", "/tmp/a.wav", status="queued")
            insert_job(f"race-r{r}-b", "local", "/tmp/b.wav", status="queued")
            # Wait for all 8 processes to reach barrier
            deadline = time.monotonic() + 15.0
            while any(not (sync_dir / f"ready_{r}_{i}").exists() for i in range(n_procs)):
                assert time.monotonic() < deadline, f"Processes stuck before round {r}"
                time.sleep(0.002)
            # Release all 8 simultaneously
            (sync_dir / f"go_{r}").write_text("1")
            while any(not (sync_dir / f"done_{r}_{i}").exists() for i in range(n_procs)):
                assert time.monotonic() < deadline, f"Processes stuck in round {r}"
                time.sleep(0.002)
            running_n = database.count_jobs_by_status("running")
            max_running_observed = max(max_running_observed, running_n)
            assert running_n <= 1, f"Round {r}: observed {running_n} running jobs!"
            # Clear running & remaining queued for next round
            conn = sqlite3.connect(str(Config().db_path))
            conn.execute("UPDATE jobs SET status = 'done' WHERE status IN ('running', 'queued')")
            conn.commit()
            conn.close()
    finally:
        outs = []
        for p in procs:
            out, err = p.communicate(timeout=15)
            assert p.returncode == 0, f"Worker process failed: {err}"
            outs.append(json.loads(out.strip()))

    per_round: dict[int, list[str]] = {}
    for claims in outs:
        for r, jid in claims:
            per_round.setdefault(r, []).append(jid)

    assert max_running_observed == 1
    assert len(per_round) == rounds
    for r in range(rounds):
        assert len(per_round[r]) == 1, f"Round {r}: {len(per_round[r])} winners: {per_round[r]}"


def test_defect_cross_process_cancel_running_keeps_running_and_does_not_release_turn(
    isolated_env, monkeypatch
):
    """Section 6: Cancelling a running job owned by another process records cancel_requested_at
    ONLY, keeps status='running', preserves the original timestamp on repeat, and never
    releases the turn to another queued job."""
    _tmp, iso = isolated_env
    j1 = "xproc-run-1"
    j2 = "xproc-q-2"
    insert_job(j1, "local", "/tmp/1.wav", status="queued")
    insert_job(j2, "local", "/tmp/2.wav", status="queued")

    env = os.environ.copy()
    env[DATA_DIR_ENV_VAR] = str(iso)
    # Child process claims j1 and stays alive holding it
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time; sys.path.insert(0, sys.argv[1]); "
            "from database import claim_next_queued_job; "
            "jid = claim_next_queued_job(worker_id='ext-proc'); "
            "print(jid, flush=True); time.sleep(30)",
            str(REPO_ROOT),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        claimed = child.stdout.readline().strip()
        assert claimed == j1

        # Cancel from this process (cross-process)
        assert jobs_mod.cancel_job(j1) is True
        snap1 = jobs_mod.get_job(j1)
        assert snap1.status == "running", f"Running job must stay running on cancel, got {snap1.status}"
        assert snap1.cancel_requested_at is not None
        first_ts = snap1.cancel_requested_at

        # Repeating cancel does not overwrite original cancel_requested_at
        time.sleep(0.02)
        assert jobs_mod.cancel_job(j1) is True
        snap2 = jobs_mod.get_job(j1)
        assert snap2.cancel_requested_at == first_ts

        # Turn is NOT released: j2 cannot be claimed
        assert claim_next_queued_job(worker_id="other-proc") is None

        # API route returns running + cancel_requested_at
        from fastapi.testclient import TestClient
        from api.main import create_app

        monkeypatch.setenv("API_TOKEN", "")
        client = TestClient(create_app())
        resp = client.post(f"/v1/jobs/{j1}/cancel")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["job"]["status"] == "running"
        assert body["job"]["cancel_requested_at"] is not None
    finally:
        child.kill()
        child.wait(timeout=5)


def test_defect_sigstop_executor_past_lease_never_loses_turn_until_dead(isolated_env):
    """Section 3 Recuperação: A real child process suspended with SIGSTOP beyond heartbeat
    expiry must NOT lose its turn. Once killed (dead), recovery frees the turn."""
    _tmp, iso = isolated_env
    j1 = "sigstop-job-1"
    j2 = "sigstop-job-2"
    insert_job(j1, "local", "/tmp/1.wav", status="queued")
    insert_job(j2, "local", "/tmp/2.wav", status="queued")

    env = os.environ.copy()
    env[DATA_DIR_ENV_VAR] = str(iso)
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time; sys.path.insert(0, sys.argv[1]); "
            "from database import claim_next_queued_job; "
            "print(claim_next_queued_job(worker_id='stop-proc'), flush=True); "
            "time.sleep(60)",
            str(REPO_ROOT),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == j1
        # Suspend process with SIGSTOP and age heartbeat past expiry
        os.kill(child.pid, signal.SIGSTOP)
        update_job_fields(j1, heartbeat_at=datetime.now() - timedelta(seconds=600))

        # Recovery must NOT release turn while suspended process is alive
        assert fail_orphan_running_jobs(stale_after_seconds=60) == []
        assert jobs_mod.get_job(j1).status == "running"
        assert claim_next_queued_job(worker_id="stealer") is None

        # Now kill child and reap it -> executor is confirmed dead -> recovery releases turn
        os.kill(child.pid, signal.SIGCONT)
        child.kill()
        child.wait(timeout=5)

        recovered = fail_orphan_running_jobs(stale_after_seconds=60)
        assert recovered == [j1]
        assert jobs_mod.get_job(j1).status == "failed"
        assert claim_next_queued_job(worker_id="next-worker") == j2
    finally:
        try:
            os.kill(child.pid, signal.SIGCONT)
        except OSError:
            pass
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


# ===========================================================================
# SECTION C — New API tests (PID reuse, cancel before terminal, maintenance lock)
# ===========================================================================


def test_new_dead_executor_with_cancel_request_and_reused_pid_recovery(isolated_env):
    """Dead executor with cancel_requested_at recovers as 'cancelled';
    a live PID with a DIFFERENT start token (PID reuse) is treated as dead and recovered."""
    # 1. Dead executor + cancel_requested_at -> cancelled
    j_cancel = "dead-cancel-1"
    insert_job(j_cancel, "local", "/tmp/c.wav", status="queued")
    assert claim_next_queued_job(worker_id="dead-w") == j_cancel
    assert jobs_mod.cancel_job(j_cancel) is True
    update_job_fields(
        j_cancel,
        heartbeat_at=datetime.now() - timedelta(seconds=600),
        executor_pid=99999999,
        executor_started_at="linux:dead-boot:0",
    )
    assert fail_orphan_running_jobs(stale_after_seconds=60) == [j_cancel]
    assert jobs_mod.get_job(j_cancel).status == "cancelled"

    # 2. Live process PID with DIFFERENT start token (simulated PID reuse) -> not alive -> recovered
    from database import get_process_identity, is_executor_alive

    j_reuse = "pid-reuse-1"
    insert_job(j_reuse, "local", "/tmp/r.wav", status="queued")
    assert claim_next_queued_job(worker_id="reuse-w") == j_reuse
    cur_pid, cur_started = get_process_identity()
    fake_old_started = cur_started + "_OLD_INCARNATION"
    assert is_executor_alive(cur_pid, cur_started) is True
    assert is_executor_alive(cur_pid, fake_old_started) is False

    update_job_fields(
        j_reuse,
        heartbeat_at=datetime.now() - timedelta(seconds=600),
        executor_pid=cur_pid,
        executor_started_at=fake_old_started,
    )
    assert fail_orphan_running_jobs(stale_after_seconds=60) == [j_reuse]
    assert jobs_mod.get_job(j_reuse).status == "failed"


@pytest.mark.parametrize("outcome", ["done", "failed", "exception"])
def test_new_cancel_requested_before_terminal_always_finalizes_cancelled(outcome):
    """EV-824 preserved under QT-02A: cancel_requested_at recorded before done/failed/exception
    always finalizes as 'cancelled' in finalize_job."""
    jid = f"fin-cancel-{outcome}"
    insert_job(jid, "local", "/tmp/x.wav", status="queued")
    assert claim_next_queued_job(worker_id="w-fin") == jid
    assert jobs_mod.cancel_job(jid) is True
    assert jobs_mod.get_job(jid).status == "running"

    target = "failed" if outcome == "exception" else outcome
    eff = finalize_job(
        jid,
        target_status=target,
        error_message="boom" if outcome == "exception" else None,
        final_log_line=f"Job finished: {target}",
    )
    assert eff == "cancelled"
    final = jobs_mod.get_job(jid)
    assert final.status == "cancelled"
    assert "Job finished: done" not in (final.log_tail or "")


def test_new_maintenance_marker_blocks_claim_clears_stale_and_cleans_on_restore_failure(
    isolated_env,
):
    """Maintenance marker in app_meta:
    - held by live process -> claim_next_queued_job returns None
    - held by dead process -> cleared automatically and claim succeeds
    - failed restore_database_guarded -> cleans up its maintenance marker."""
    tmp_path, _iso = isolated_env
    bkp_dir = tmp_path / "bkp"
    bkp = backup_database(str(bkp_dir))

    # 1. Live maintenance marker blocks claim
    from database import MAINTENANCE_META_KEY, get_process_identity

    pid, started = get_process_identity()
    conn = sqlite3.connect(str(Config().db_path))
    conn.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)",
        (MAINTENANCE_META_KEY, json.dumps({"pid": pid, "started_at": started, "reason": "test"})),
    )
    conn.commit()
    conn.close()

    insert_job("m-job-1", "local", "/tmp/m1.wav", status="queued")
    assert claim_next_queued_job(worker_id="w-m") is None

    # 2. Stale (dead process) maintenance marker is removed and claim succeeds
    conn = sqlite3.connect(str(Config().db_path))
    conn.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)",
        (
            MAINTENANCE_META_KEY,
            json.dumps({"pid": 99999999, "started_at": "linux:dead-boot:0", "reason": "crashed"}),
        ),
    )
    conn.commit()
    conn.close()

    assert claim_next_queued_job(worker_id="w-m") == "m-job-1"
    update_job_fields("m-job-1", status="done")

    # 3. Failed restore cleans up its maintenance marker
    def boom_hook(_tmp_file, _dest):
        raise RuntimeError("simulated mid-restore failure")

    with pytest.raises(RuntimeError, match="simulated mid-restore failure"):
        restore_database_guarded(str(bkp), before_replace_hook=boom_hook)

    conn = sqlite3.connect(str(Config().db_path))
    row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (MAINTENANCE_META_KEY,)).fetchone()
    conn.close()
    assert row is None, f"Maintenance marker leaked after failed restore: {row}"


def test_defect_exit_cancel_and_shutdown_respect_deadline_under_exclusive_lock(isolated_env):
    """EV-865 #2: Under BEGIN EXCLUSIVE in another process, request_exit_cancel and
    shutdown_worker_for_exit(timeout=9) must not double-wait 10 s and must stay well within deadline."""
    _tmp, _iso = isolated_env
    jid = "exit-lock-job-1"
    insert_job(jid, "local", "/tmp/lock.wav", status="queued")
    assert claim_next_queued_job(worker_id="w-lock") == jid

    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3, sys, time\n"
            "c = sqlite3.connect(sys.argv[1])\n"
            "c.isolation_level = None\n"
            "c.execute('BEGIN EXCLUSIVE')\n"
            "print('LOCKED', flush=True)\n"
            "time.sleep(12.0)\n"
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

        t0 = time.monotonic()
        jobs_mod.request_exit_cancel(jid, busy_timeout_ms=300)
        dt_req = time.monotonic() - t0

        t1 = time.monotonic()
        jobs_mod.shutdown_worker_for_exit(jid, timeout=9.0)
        dt_shut = time.monotonic() - t1

        assert dt_req < 5.0, f"request_exit_cancel took too long under BEGIN EXCLUSIVE: {dt_req:.2f}s"
        assert dt_shut < 8.5, f"shutdown_worker_for_exit(timeout=9) exceeded deadline: {dt_shut:.2f}s"
    finally:
        holder.kill()
        holder.wait(timeout=5)
        from utils.runtime_stats import reset_child_shutdown

        reset_child_shutdown()


def test_new_restore_sets_maintenance_during_restore_and_cleans_v3_backup_running_and_marker(
    isolated_env,
):
    """Mutation coverage:
    - Maintenance marker IS present in app_meta DURING restore_database_guarded (blocking claims)
    - A v3 backup containing a 'running' job and a 'maintenance_lock' has running->failed and marker cleared."""
    from database import MAINTENANCE_META_KEY, get_process_identity

    tmp_path, _iso = isolated_env
    bkp_dir = tmp_path / "bkp_v3"
    bkp = backup_database(str(bkp_dir))

    # Inject a running job (with fresh heartbeat!) and a maintenance_lock from ANOTHER owner into the v3 backup itself
    bconn = sqlite3.connect(str(bkp))
    bconn.execute(
        "INSERT INTO jobs (id, status, input_type, input_value, worker_id, heartbeat_at, kind, contract_version) "
        "VALUES ('bkp-running-1', 'running', 'local', '/tmp/r.wav', 'old-w', ?, 'transcribe', 2)",
        (datetime.now().isoformat(),),
    )
    bconn.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)",
        (
            MAINTENANCE_META_KEY,
            json.dumps({"pid": 999991, "started_at": "linux:foreign-boot:999991", "reason": "stale-from-bkp"}),
        ),
    )
    bconn.commit()
    bconn.close()

    observed = {"marker_during": None, "claim_during": "unset"}

    def inspect_during_restore(_tmp_file, live_dest):
        c = sqlite3.connect(str(live_dest))
        row = c.execute("SELECT value FROM app_meta WHERE key = ?", (MAINTENANCE_META_KEY,)).fetchone()
        c.close()
        observed["marker_during"] = row[0] if row else None
        # Also verify claim_next_queued_job refuses while marker is set
        observed["claim_during"] = claim_next_queued_job(worker_id="intruder")

    restore_database_guarded(str(bkp), before_replace_hook=inspect_during_restore)

    # 1. Marker was set during restore and blocked claims
    assert observed["marker_during"] is not None, "Maintenance marker was NOT set during restore!"
    assert observed["claim_during"] is None

    # 2. After restore from v3 backup: running job was failed and backup's maintenance_lock was removed
    restored_job = jobs_mod.get_job("bkp-running-1")
    assert restored_job is not None and restored_job.status == "failed"
    c = sqlite3.connect(str(Config().db_path))
    row_after = c.execute("SELECT value FROM app_meta WHERE key = ?", (MAINTENANCE_META_KEY,)).fetchone()
    c.close()
    assert row_after is None, f"Backup maintenance_lock was NOT cleared: {row_after}"


def test_new_dead_executor_valid_hb_zombie_boot_id_and_pre_start_cancel(isolated_env):
    """Mutation coverage:
    - Dead executor with valid (non-expired) heartbeat does NOT lose turn yet
    - Real Linux zombie process counts as dead (is_executor_alive == False)
    - Different boot_id counts as dead (is_executor_alive == False)
    - Queued job with cancel_requested_at set before start is never claimed."""
    from database import claim_specific_queued_job, get_process_identity, is_executor_alive

    # 1. Dead executor with VALID heartbeat -> NOT recovered yet
    j_valid_hb = "dead-valid-hb-1"
    insert_job(j_valid_hb, "local", "/tmp/v.wav", status="queued")
    assert claim_next_queued_job(worker_id="w-vhb") == j_valid_hb
    update_job_fields(
        j_valid_hb,
        heartbeat_at=datetime.now(),
        executor_pid=99999999,
        executor_started_at="linux:dead-boot:0",
    )
    assert fail_orphan_running_jobs(stale_after_seconds=120) == []
    assert jobs_mod.get_job(j_valid_hb).status == "running"
    update_job_fields(j_valid_hb, status="done")

    # 2. Real Linux zombie process counts as dead
    zproc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from database import get_process_identity; "
            "pid, st = get_process_identity(); print(st, flush=True)",
            str(REPO_ROOT),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        z_started = zproc.stdout.readline().strip()
        # Wait briefly for child to exit WITHOUT calling zproc.wait() -> becomes zombie ('Z')
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                st = Path(f"/proc/{zproc.pid}/stat").read_text(encoding="utf-8", errors="replace")
                if ") Z " in st:
                    break
            except FileNotFoundError:
                break
            time.sleep(0.01)
        assert is_executor_alive(zproc.pid, z_started) is False, "Zombie process must count as dead"
    finally:
        zproc.wait(timeout=5)

    # 3. Different boot_id counts as dead
    cur_pid, cur_started = get_process_identity()
    assert cur_started.startswith("linux:")
    parts = cur_started.split(":", 2)
    diff_boot = f"linux:00000000-0000-0000-0000-000000000000:{parts[2]}"
    assert is_executor_alive(cur_pid, diff_boot) is False, "Different boot_id must count as dead"

    # 4. Pre-start cancel_requested_at on queued job prevents claiming
    j_pre = "pre-cancel-q-1"
    insert_job(j_pre, "local", "/tmp/p.wav", status="queued")
    update_job_fields(j_pre, cancel_requested_at=datetime.now())
    assert claim_next_queued_job(worker_id="w-pre") is None
    assert claim_specific_queued_job(j_pre, worker_id="w-pre") is False

