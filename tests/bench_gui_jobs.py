#!/usr/bin/env python3
"""Opt-in isolated GUI & job-layer performance benchmark (GUI-PERF-001).

Runs entirely inside a temporary directory on ext4 (same filesystem class as the
real SQLite database, never tmpfs) with isolated SQLite copy, output directory,
disabled notifications/RAG/cookies, and cleared queue so real user data and
pending queue items are never touched.

Usage (under Xvfb):
    xvfb-run -a ~/.local/opt/down-youtube-venv/bin/python -B tests/bench_gui_jobs.py \\
        --json-out /path/to/results.json

QT-09 adds the PySide6 window and a comparison of three modes (no interface, Tkinter,
PySide6), each run in its own process, in balanced order, with a thermal wait:
    ... tests/bench_gui_jobs.py --qt-suite --json-out qt.json
    ... tests/bench_gui_jobs.py --three-modes short --json-out short.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", errors="replace")).hexdigest()


def _percentiles(values: List[float]) -> Dict[str, float]:
    if not values:
        return {"count": 0, "median": 0.0, "p95": 0.0, "max": 0.0, "min": 0.0}
    s = sorted(values)
    idx95 = min(len(s) - 1, int(len(s) * 0.95))
    return {
        "count": len(s),
        "min": round(s[0], 3),
        "median": round(statistics.median(s), 3),
        "p95": round(s[idx95], 3),
        "max": round(s[-1], 3),
    }


def _filesystem_type(path: Path) -> str:
    try:
        out = subprocess.check_output(
            ["df", "-T", str(path)], text=True, stderr=subprocess.DEVNULL
        ).splitlines()
        if len(out) >= 2:
            return out[1].split()[1]
    except Exception:
        pass
    return "unknown"


def _rss_mb() -> float:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024.0, 2)
    except Exception:
        pass
    return 0.0


def _collect_environment_info(work_root: Path, real_db_path: Path) -> Dict[str, Any]:
    git_rev = "unknown"
    git_branch = "unknown"
    git_dirty_files: List[str] = []
    try:
        git_rev = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=str(REPO_ROOT), text=True
        ).strip()
        git_branch = subprocess.check_output(
            ["git", "branch", "--show-current"], cwd=str(REPO_ROOT), text=True
        ).strip()
        status_out = subprocess.check_output(
            ["git", "status", "-s"], cwd=str(REPO_ROOT), text=True
        ).splitlines()
        git_dirty_files = [line.strip() for line in status_out if line.strip()]
    except Exception:
        pass

    launcher_path = Path.home() / ".local/bin/youtube-transcriber"
    launcher_app_dir = "missing"
    if launcher_path.is_file():
        for line in launcher_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().startswith("APP_DIR="):
                launcher_app_dir = line.split("=", 1)[1].strip().strip('"').strip("'")
                break

    venv_py = Path.home() / ".local/opt/down-youtube-venv/bin/python"
    local_venv_py = REPO_ROOT / ".venv/bin/python"

    def _py_ver(p: Path) -> str:
        if not p.is_file():
            return "not-found"
        try:
            return subprocess.check_output([str(p), "--version"], text=True).strip()
        except Exception:
            return "error"

    cpu_model = platform.processor() or "unknown"
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.lower().startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
    except Exception:
        pass

    gpu_info = "none"
    try:
        gpu_info = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,driver_version",
                "--format=csv,noheader",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        pass

    db_size_kb = round(real_db_path.stat().st_size / 1024.0, 1) if real_db_path.is_file() else 0.0
    db_journal = "unknown"
    db_counts: Dict[str, int] = {}
    if real_db_path.is_file():
        conn = sqlite3.connect(f"file:{real_db_path}?mode=ro", uri=True)
        try:
            db_journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
            for tbl in ("videos", "transcriptions", "history", "jobs", "queue", "settings"):
                try:
                    db_counts[tbl] = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                except Exception:
                    db_counts[tbl] = -1
        finally:
            conn.close()

    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "git_rev": git_rev,
        "git_branch": git_branch,
        "git_status_entries": git_dirty_files,
        "prereq_worktree_clean_of_product_changes": all(
            e.startswith(("?? docs/qa/", "?? tests/bench_gui_jobs.py")) for e in git_dirty_files
        ),
        "prereq_launcher_app_dir": launcher_app_dir,
        "prereq_launcher_detached_from_worktree": (
            launcher_app_dir != str(REPO_ROOT) and launcher_app_dir != "missing"
        ),
        "python_active": sys.executable,
        "python_active_version": sys.version.split()[0],
        "python_installed_venv": _py_ver(venv_py),
        "python_repo_venv": _py_ver(local_venv_py),
        "os": platform.platform(),
        "cpu_model": cpu_model,
        "cpu_count": os.cpu_count(),
        "gpu": gpu_info,
        "real_db_fs": _filesystem_type(real_db_path.parent),
        "bench_work_fs": _filesystem_type(work_root),
        "real_db_size_kb": db_size_kb,
        "real_db_journal_mode": db_journal,
        "real_db_row_counts": db_counts,
    }


def _read_real_settings(real_db_path: Path) -> Dict[str, str]:
    keys = (
        "output_dir",
        "ffmpeg_path",
        "whisper_cli",
        "whisper_model",
        "whisper_vad_model",
        "whisper_vad_enabled",
        "whisper_language",
        "whisper_threads",
        "whisper_use_gpu",
        "whisper_beam_size",
        "whisper_best_of",
        "whisper_long_audio_threshold_seconds",
        "whisper_chunk_seconds",
        "whisper_chunk_overlap_seconds",
        "whisper_prefer_silence_chunks",
        "whisper_chunk_silence_search_seconds",
        "whisper_max_context",
        "whisper_suppress_nst",
        "theme",
    )
    out: Dict[str, str] = {}
    if not real_db_path.is_file():
        return out
    conn = sqlite3.connect(f"file:{real_db_path}?mode=ro", uri=True)
    try:
        for k in keys:
            r = conn.execute("SELECT value FROM settings WHERE key = ?", (k,)).fetchone()
            if r is not None and r[0] is not None:
                out[k] = str(r[0])
    finally:
        conn.close()
    return out


def _sanitize_temp_db(tmp_db: Path, isolated_output_dir: Path) -> None:
    """Remove private text/URLs/credentials/queue from the temp copy."""
    conn = sqlite3.connect(str(tmp_db))
    try:
        cur = conn.cursor()
        # Clear pending queue and neutralize historical jobs so nothing real runs
        cur.execute("DELETE FROM queue")
        cur.execute("UPDATE jobs SET status='done', input_value='sanitized', log_tail='', progress_json=NULL, result_json=NULL")
        cur.execute("UPDATE videos SET url='https://example.invalid/v/' || id, title='Video ' || id, channel='Channel ' || (id % 7), audio_path=NULL, video_path=NULL, thumbnail_url=NULL")
        cur.execute("UPDATE transcriptions SET full_text='sanitized text ' || id, segments_json=NULL")
        cur.execute("UPDATE history SET output_file=NULL, audio_path=NULL, video_path=NULL, error_message=NULL")
        for tbl in ("chat_messages", "chat_sessions", "translations", "transcription_revisions", "rag_index_jobs"):
            try:
                cur.execute(f"DELETE FROM {tbl}")
            except Exception:
                pass
        # Disable external side effects and point output_dir to isolated sandbox
        overrides = {
            "output_dir": str(isolated_output_dir),
            "cookies_path": "",
            "notifications_enabled": "0",
            "rag_enabled": "0",
            "keep_audio": "0",
            "keep_video": "0",
        }
        for k, v in overrides.items():
            cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, v))
        conn.commit()
    finally:
        conn.close()


def _populate_synthetic_db(tmp_db: Path, n_videos: int = 1000) -> None:
    conn = sqlite3.connect(str(tmp_db))
    try:
        cur = conn.cursor()
        cur.executemany(
            "INSERT INTO videos (url, video_id, title, channel, duration, source_site) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (f"https://www.youtube.com/watch?v=syn{i:06d}", f"syn{i:06d}", f"Synthetic {i}", "Bench", 300, "youtube")
                for i in range(n_videos)
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _find_media_by_duration(output_dir: Path, target_seconds: float, tol_seconds: float = 15.0) -> Optional[Path]:
    if not output_dir.is_dir():
        return None
    for f in sorted(output_dir.iterdir(), key=lambda p: p.stat().st_size if p.is_file() else 0, reverse=True):
        if not f.is_file() or f.suffix.lower() not in {".wav", ".mp4", ".mkv", ".m4a", ".mp3", ".webm", ".opus"}:
            continue
        try:
            dur = float(
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "format=duration",
                        "-of",
                        "default=noprint_wrappers=1:nokey=1",
                        str(f),
                    ],
                    text=True,
                    stderr=subprocess.DEVNULL,
                ).strip()
            )
            if abs(dur - target_seconds) <= tol_seconds:
                return f
        except Exception:
            continue
    return None


def _prepare_wav_sample(
    ffmpeg_path: str,
    src_media: Path,
    dst_wav: Path,
    duration_seconds: Optional[float] = None,
) -> Tuple[float, str]:
    cmd = [ffmpeg_path or "ffmpeg", "-y", "-i", str(src_media)]
    if duration_seconds is not None:
        cmd.extend(["-t", str(duration_seconds)])
    cmd.extend(["-vn", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(dst_wav)])
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    dur = float(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(dst_wav),
            ],
            text=True,
        ).strip()
    )
    return round(dur, 3), _sha256_file(dst_wav)


def _patch_database_path(tmp_db: Path):
    import database

    def _tmp_connect():
        return sqlite3.connect(str(tmp_db), detect_types=sqlite3.PARSE_DECLTYPES)

    database._connect = _tmp_connect
    return _tmp_connect


def run_sql_and_contention_suite(tmp_db: Path, label: str, n_cycles: int = 200) -> Dict[str, Any]:
    import database
    import app.jobs as jobs

    tmp_connect = _patch_database_path(tmp_db)
    database.init_database()
    jid = jobs.create_job(url="https://example.invalid/watch?v=bench001", auto_start=False)

    # 1. SQL statement trace
    sql_log: List[str] = []

    def traced_connect():
        conn = tmp_connect()
        conn.set_trace_callback(
            lambda s: sql_log.append(s.strip().split()[0].upper() if s.strip() else "")
        )
        return conn

    database._connect = traced_connect

    def _trace(fn):
        sql_log.clear()
        fn()
        return {"total": len(sql_log), "by_verb": dict(Counter(sql_log).most_common())}

    sql_counts = {
        "init_database": _trace(database.init_database),
        "get_job": _trace(lambda: jobs.get_job(jid)),
        "get_job_row": _trace(lambda: database.get_job_row(jid)),
        "update_progress": _trace(
            lambda: jobs.update_progress(
                jid,
                {
                    "stage": "download",
                    "percent": 50,
                    "speed": "5 MiB/s",
                    "eta": "10s",
                    "downloaded_mb": 10.0,
                    "total_mb": 20.0,
                },
            )
        ),
        "append_log": _trace(lambda: jobs.append_log(jid, "bench line")),
    }

    # Restore untrace connect
    database._connect = tmp_connect

    def _bench(fn, count=n_cycles):
        wall_ms = []
        cpu_ms = []
        for _ in range(count):
            t0 = time.perf_counter()
            c0 = time.process_time()
            fn()
            c1 = time.process_time()
            t1 = time.perf_counter()
            wall_ms.append((t1 - t0) * 1000.0)
            cpu_ms.append((c1 - c0) * 1000.0)
        return {"wall_ms": _percentiles(wall_ms), "cpu_ms": _percentiles(cpu_ms)}

    timings = {
        "init_database": _bench(database.init_database, count=min(n_cycles, 100)),
        "get_job": _bench(lambda: jobs.get_job(jid), count=n_cycles),
        "get_job_row": _bench(lambda: database.get_job_row(jid), count=n_cycles),
        "update_progress": _bench(
            lambda: jobs.update_progress(
                jid,
                {
                    "stage": "download",
                    "percent": 51,
                    "speed": "5 MiB/s",
                    "eta": "9s",
                    "downloaded_mb": 10.5,
                    "total_mb": 20.0,
                },
            ),
            count=min(n_cycles, 100),
        ),
        "append_log": _bench(lambda: jobs.append_log(jid, "benchmark log line"), count=min(n_cycles, 100)),
    }

    # Burst of 100 progress events (3 runs)
    bursts_ms = []
    for _ in range(3):
        t0 = time.perf_counter()
        for i in range(100):
            jobs.update_progress(
                jid,
                {
                    "stage": "download",
                    "percent": i,
                    "speed": "5 MiB/s",
                    "eta": "9s",
                    "downloaded_mb": float(i),
                    "total_mb": 100.0,
                },
            )
        bursts_ms.append(round((time.perf_counter() - t0) * 1000.0, 2))

    # Controlled 300ms BEGIN IMMEDIATE lock contention
    contention = {}
    for op_name, fn in (
        ("get_job_row", lambda: database.get_job_row(jid)),
        ("get_job", lambda: jobs.get_job(jid)),
    ):
        started = threading.Event()

        def _writer():
            c = sqlite3.connect(str(tmp_db))
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE jobs SET expanded_count = expanded_count + 1 WHERE id = ?", (jid,))
            started.set()
            time.sleep(0.30)
            c.commit()
            c.close()

        t = threading.Thread(target=_writer)
        t.start()
        started.wait()
        t0 = time.perf_counter()
        fn()
        dt_ms = (time.perf_counter() - t0) * 1000.0
        t.join()
        contention[op_name] = round(dt_ms, 2)

    # Log truncation bug reproduction (GUI-08)
    jid_log = jobs.create_job(url="https://example.invalid/watch?v=logbug", auto_start=False)
    chunk = "X" * 500
    for i in range(30):
        jobs.append_log(jid_log, f"line-{i:02d}-{chunk}")
    before = jobs.get_job(jid_log)
    poll_len = len(before.log_tail or "")
    jobs.append_log(jid_log, "NEW_MESSAGE_AFTER_12000_LIMIT")
    after = jobs.get_job(jid_log)
    log_bug = {
        "limit_chars": jobs.LOG_TAIL_MAX_CHARS,
        "len_before": poll_len,
        "len_after": len(after.log_tail or ""),
        "persisted_in_db": "NEW_MESSAGE_AFTER_12000_LIMIT" in (after.log_tail or ""),
        "gui_len_check_detects": len(after.log_tail or "") > poll_len,
    }

    return {
        "scenario": label,
        "sql_counts": sql_counts,
        "timings": timings,
        "burst_100_update_progress_ms": bursts_ms,
        "contention_300ms_lock_ms": contention,
        "log_truncation_bug": log_bug,
    }


def run_gui_tk_suite(tmp_db: Path, isolated_out: Path, n_cycles: int = 200) -> Dict[str, Any]:
    import tkinter as tk
    import database
    import app.jobs as jobs
    import gui.app as gui_app_mod
    from gui.app import YouTubeTranscriberApp

    _patch_database_path(tmp_db)
    orig_start = jobs.start_worker_loop
    orig_gui_start = gui_app_mod.start_worker_loop
    jobs.start_worker_loop = lambda: None
    gui_app_mod.start_worker_loop = lambda: None
    try:
        root = tk.Tk()
        t0 = time.perf_counter()
        app = YouTubeTranscriberApp(root)
        root.update_idletasks()
        gui_init_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        jid = jobs.create_job(url="https://example.invalid/watch?v=guibench", auto_start=False)
        database.update_job_fields(jid, status="running")
        for payload in (
            {"stage": "pipeline_mode", "mode": "traditional"},
            {"stage": "download", "percent": 100, "speed": "7.02 MiB/s", "eta": "0s", "downloaded_mb": 23.2, "total_mb": 23.2},
            {"stage": "conversion", "percent": 100, "format": "PCM 16kHz Mono", "speed": "12.0", "size_mb": 45.0},
            {"stage": "transcription", "percent": 42, "elapsed": "01:12", "model": "ggml-small.bin", "threads": 0, "words": 320},
            {"stage": "nerd_download", "format": "251", "codec": "opus", "url": "https://example.invalid/v/1"},
            {"stage": "nerd_conversion", "ffmpeg_command": "-ar 16000 -ac 1", "sample_rate": "16000 Hz", "channels": "mono"},
            {"stage": "nerd_transcription", "model": "ggml-small.bin", "backend": "whisper.cpp", "speed": "5.0x"},
            {"stage": "nerd_filesystem", "output_dir": str(isolated_out), "video_id": "bench001"},
        ):
            jobs.update_progress(jid, payload)

        app.active_job_id = jid
        app._stats_output_dir = str(isolated_out)
        app._stats_disk_baseline_mb = 0.0
        app._last_download_mb = 23.2

        # 200 normal cycles separating SQL vs Tk draw vs Python CPU
        poll_wall, poll_cpu, sql_wall, draw_wall = [], [], [], []
        for _ in range(n_cycles):
            t0 = time.perf_counter()
            c0 = time.process_time()
            job = jobs.get_job(jid)
            t1 = time.perf_counter()
            app._apply_progress_state(job.progress)
            app._refresh_general_stats(job)
            root.update_idletasks()
            c1 = time.process_time()
            t2 = time.perf_counter()
            poll_wall.append((t2 - t0) * 1000.0)
            poll_cpu.append((c1 - c0) * 1000.0)
            sql_wall.append((t1 - t0) * 1000.0)
            draw_wall.append((t2 - t1) * 1000.0)

        # Measure 50ms Tk event lag during 50 poll cycles + 1 contention lock of 300ms
        lag_normal_ms: List[float] = []
        lag_contention_ms: List[float] = []
        stop_timer: Dict[str, Any] = {"flag": False, "in_contention": False, "after_id": None}
        last_tick = {"t": time.perf_counter()}

        def _tick_50ms():
            now = time.perf_counter()
            lag = max(0.0, (now - last_tick["t"]) * 1000.0 - 50.0)
            if stop_timer["in_contention"]:
                lag_contention_ms.append(lag)
            else:
                lag_normal_ms.append(lag)
            last_tick["t"] = now
            if not stop_timer["flag"]:
                stop_timer["after_id"] = root.after(50, _tick_50ms)

        stop_timer["after_id"] = root.after(50, _tick_50ms)
        # Normal polling via real Tk event loop for ~2.5s
        end_normal = time.perf_counter() + 2.5
        next_poll = time.perf_counter()
        while time.perf_counter() < end_normal:
            if time.perf_counter() >= next_poll:
                job = jobs.get_job(jid)
                app._apply_progress_state(job.progress)
                app._refresh_general_stats(job)
                next_poll += 0.2
            root.update()
            time.sleep(0.005)

        # Contention test inside Tk event loop (300ms BEGIN IMMEDIATE lock)
        stop_timer["in_contention"] = True
        lock_started = threading.Event()

        def _hold_lock():
            c = sqlite3.connect(str(tmp_db))
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE jobs SET expanded_count = expanded_count + 1 WHERE id = ?", (jid,))
            lock_started.set()
            time.sleep(0.30)
            c.commit()
            c.close()

        t_lock = threading.Thread(target=_hold_lock)
        t_lock.start()
        lock_started.wait()
        t_c0 = time.perf_counter()
        job = jobs.get_job(jid)
        app._apply_progress_state(job.progress)
        root.update()
        gui_poll_under_300ms_lock_ms = round((time.perf_counter() - t_c0) * 1000.0, 2)
        t_lock.join()
        root.update()
        stop_timer["flag"] = True
        if stop_timer["after_id"] is not None:
            try:
                root.after_cancel(stop_timer["after_id"])
            except Exception:
                pass

        # Tabs refresh
        lib_ms, hist_ms = [], []
        for _ in range(10):
            t0 = time.perf_counter()
            app.library_tab.refresh()
            root.update_idletasks()
            lib_ms.append((time.perf_counter() - t0) * 1000.0)
            t0 = time.perf_counter()
            app.history_tab.refresh()
            root.update_idletasks()
            hist_ms.append((time.perf_counter() - t0) * 1000.0)

        # Memory / threads after 20 simulated sequential jobs
        database.update_job_fields(jid, status="done")  # only one job may be running
        rss_before = _rss_mb()
        threads_before = threading.active_count()
        for k in range(20):
            sj = jobs.create_job(url=f"https://example.invalid/watch?v=seq{k}", auto_start=False)
            database.update_job_fields(sj, status="running")
            for pct in (25, 50, 75, 100):
                jobs.update_progress(sj, {"stage": "transcription", "percent": pct, "elapsed": "00:10"})
                jobs.append_log(sj, f"job {k} progress {pct}%")
            database.update_job_fields(sj, status="done")
            job_obj = jobs.get_job(sj)
            app._apply_progress_state(job_obj.progress)
            root.update_idletasks()
        rss_after = _rss_mb()
        threads_after = threading.active_count()

        root.destroy()
        return {
            "gui_init_ms": gui_init_ms,
            "poll_cycle_wall_ms": _percentiles(poll_wall),
            "poll_cycle_cpu_ms": _percentiles(poll_cpu),
            "poll_sql_wall_ms": _percentiles(sql_wall),
            "poll_draw_wall_ms": _percentiles(draw_wall),
            "tk_50ms_event_lag_normal_ms": _percentiles(lag_normal_ms),
            "tk_50ms_event_lag_contention_ms": _percentiles(lag_contention_ms),
            "gui_poll_under_300ms_lock_ms": gui_poll_under_300ms_lock_ms,
            "library_refresh_ms": _percentiles(lib_ms),
            "history_refresh_ms": _percentiles(hist_ms),
            "after_20_jobs": {
                "rss_before_mb": rss_before,
                "rss_after_mb": rss_after,
                "rss_delta_mb": round(rss_after - rss_before, 2),
                "threads_before": threads_before,
                "threads_after": threads_after,
            },
        }
    finally:
        jobs.start_worker_loop = orig_start
        gui_app_mod.start_worker_loop = orig_gui_start


def _open_qt_window():
    """The real PySide6 window, already shown and with its own start-up finished."""
    from gui_qt.window import MainWindow, create_application
    from main import _validate_qt_data

    app = create_application()
    app.setQuitOnLastWindowClosed(False)
    window = MainWindow(validate=_validate_qt_data, error_titles={})
    ready: List[bool] = []
    window.ready.connect(lambda: (window.show(), ready.append(True)))
    _qt_until(app, lambda: ready)
    return app, window


def _qt_until(app, predicate, timeout: float = 60.0) -> None:
    """Runs the event loop until the condition holds."""
    from PySide6.QtCore import QEventLoop, QTimer

    if predicate():
        return
    loop = QEventLoop()  # app.quit() would also ask the window to close
    state = {"late": False}
    deadline = time.perf_counter() + timeout
    timer = QTimer()

    def check():
        state["late"] = time.perf_counter() > deadline
        if state["late"] or predicate():
            loop.quit()

    timer.timeout.connect(check)
    timer.start(5)
    loop.exec()
    timer.stop()
    if state["late"]:
        raise TimeoutError("The window did not reach the expected state")


def _close_qt_window(app, window) -> None:
    window.close()
    _qt_until(app, lambda: window._finished)


class _QtLag:
    """How late a 50 ms timer fires on the main thread, as in the Tkinter measurement."""

    def __init__(self):
        from PySide6.QtCore import Qt, QTimer

        self.values: List[float] = []
        self._last = time.perf_counter()
        self._timer = QTimer()
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._tick)
        self._timer.start(50)

    def _tick(self):
        now = time.perf_counter()
        self.values.append(max(0.0, (now - self._last) * 1000.0 - 50.0))
        self._last = now

    def stop(self) -> List[float]:
        self._timer.stop()
        return self.values


def _time_qt_updates(page) -> List[float]:
    """Main-thread cost of each real update of the job card, drawing included."""
    values: List[float] = []
    original = page._observed

    def observed(snap):
        t0 = time.perf_counter()
        original(snap)
        page.card.repaint()
        values.append((time.perf_counter() - t0) * 1000.0)

    page._observed = observed
    return values


def run_gui_qt_suite(tmp_db: Path, isolated_out: Path, n_cycles: int = 200) -> Dict[str, Any]:
    """The PySide6 counterpart of run_gui_tk_suite. The data folder must already hold tmp_db."""
    import app.jobs as jobs
    import database
    from gui_qt.pages import new_transcription
    from gui_qt.pages.new_transcription import observe

    jobs.start_worker_loop = lambda *a, **k: None
    t0 = time.perf_counter()
    app, window = _open_qt_window()
    init_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    page = window.navigate("new_transcription")
    updates = _time_qt_updates(page)

    def running(tag):
        jid = jobs.create_job(url=f"https://example.invalid/watch?v={tag}", auto_start=False)
        database.update_job_fields(jid, status="running", executor_pid=os.getpid())
        return jid

    jid = running("qtbench")
    _qt_until(app, lambda: page.current == jid)
    # Regime normal: a new progress and a new log line between two readings.
    sql_ms: List[float] = []
    updates.clear()
    for i in range(n_cycles):
        jobs.update_progress(jid, {"stage": "transcription", "percent": i * 100 // n_cycles, "elapsed": "00:10",
                                   "model": "ggml-small.bin", "words": i * 7})
        jobs.append_log(jid, f"linha {i} " + "x" * 80)
        t0 = time.perf_counter()
        snap = observe(jid, [])  # in the program this runs outside the main thread
        sql_ms.append((time.perf_counter() - t0) * 1000.0)
        page._observed(snap)
        app.processEvents()
    update_ms = updates[:]

    lag = _QtLag()
    deadline = time.perf_counter() + 5
    _qt_until(app, lambda: time.perf_counter() > deadline)
    lag_normal = lag.stop()

    # Another connection holds the write lock for 300 ms while the window keeps reading.
    def hold():
        c = sqlite3.connect(str(tmp_db))
        c.execute("BEGIN IMMEDIATE")
        time.sleep(0.30)
        c.commit()
        c.close()

    lag = _QtLag()
    updates.clear()
    for _ in range(5):
        thread = threading.Thread(target=hold)
        thread.start()
        _qt_until(app, lambda: not thread.is_alive())
    lag_lock, updates_lock = lag.stop(), updates[:]
    database.update_job_fields(jid, status="done")
    _qt_until(app, lambda: page._reported)

    new_transcription.ACTIVE_MS = new_transcription.IDLE_MS = 20  # nothing is timed below; do not wait
    # Memory and threads: the same 20 jobs, repeated to tell growth from a first allocation.
    memory = [(0, _rss_mb(), threading.active_count())]
    for k in range(60):
        sj = running(f"seq{k}")
        for pct in (25, 50, 75, 100):
            jobs.update_progress(sj, {"stage": "transcription", "percent": pct, "elapsed": "00:10"})
            jobs.append_log(sj, f"job {k} progress {pct}%")
        _qt_until(app, lambda: page.current == sj)
        database.update_job_fields(sj, status="done")
        _qt_until(app, lambda: page._reported)
        if k % 20 == 19:
            memory.append((k + 1, _rss_mb(), threading.active_count()))

    lists = {}
    for name in ("library", "history"):
        view = window.navigate(name)
        _qt_until(app, lambda: not getattr(view, "_loading", False))
        times = []
        for _ in range(10):
            t0 = time.perf_counter()
            (view.refresh if name == "library" else view.resync)()
            _qt_until(app, lambda: not getattr(view, "_loading", False))
            times.append((time.perf_counter() - t0) * 1000.0)
        lists[name + "_refresh_ms"] = _percentiles(times)
    _close_qt_window(app, window)
    return {
        "gui_init_ms": init_ms,
        "update_and_draw_ms": _percentiles(update_ms),
        "read_outside_main_thread_ms": _percentiles(sql_ms),
        "qt_50ms_event_lag_normal_ms": _percentiles(lag_normal),
        "qt_50ms_event_lag_contention_ms": _percentiles(lag_lock),
        "update_under_300ms_lock_ms": _percentiles(updates_lock),
        **lists,
        "memory_mb_and_threads_after_jobs": memory,
    }


def run_qt_library_suite(tmp_db: Path, n_items: int) -> Dict[str, Any]:
    """Opens and scrolls a library with a different local cover for each item."""
    import app.jobs as jobs
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QImage

    covers = tmp_db.parent / "covers"
    covers.mkdir()
    conn = sqlite3.connect(str(tmp_db))
    for table in ("transcriptions", "videos"):
        conn.execute(f"DELETE FROM {table}")
    for i in range(n_items):
        path = covers / f"{i}.png"
        image = QImage(320, 180, QImage.Format.Format_RGB32)
        image.fill(QColor.fromHsv(i % 360, 120 + i % 130, 90 + i % 160))
        image.save(str(path))
        video = conn.execute("INSERT INTO videos (url, video_id, title, channel, duration, thumbnail_url) VALUES (?,?,?,?,?,?)",
                             (f"https://example.invalid/{i}", f"b{i}", f"Aula {i}", "Canal", 300, path.as_uri())).lastrowid
        conn.execute("INSERT INTO transcriptions (video_id, language, full_text, word_count) VALUES (?,?,?,?)",
                     (video, "portuguese", f"texto {i} " * 40, 80))
    conn.commit()
    conn.close()
    jobs.start_worker_loop = lambda *a, **k: None
    app, window = _open_qt_window()
    t0 = time.perf_counter()
    page = window.navigate("library")
    _qt_until(app, lambda: page.model.rowCount() and not page._loading)
    first_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    lag = _QtLag()
    frames, bar = [], page.view.verticalScrollBar()
    rss = _rss_mb()
    while page.model.rowCount() < page.model.total or bar.value() < bar.maximum():
        bar.setValue(min(bar.maximum(), bar.value() + page.view.viewport().height()))
        f0 = time.perf_counter()
        page.view.viewport().repaint()
        frames.append((time.perf_counter() - f0) * 1000.0)
        app.processEvents()
        _qt_until(app, lambda: not page._loading)
    result = {"items": page.model.rowCount(), "first_page_ms": first_ms, "frame_ms": _percentiles(frames),
              "event_lag_ms": _percentiles(lag.stop()), "rss_growth_mb": round(_rss_mb() - rss, 1)}
    _close_qt_window(app, window)
    return result


def run_whisper_gui_pair(
    tmp_db: Path,
    isolated_out: Path,
    wav_path: Path,
    settings: Dict[str, str],
    gui_enabled: bool,
    run_tag: str,
    toolkit: str = "tk",
) -> Dict[str, Any]:
    """Run one real Whisper transcription through app.jobs with GUI polling ON or OFF."""
    import database
    import app.jobs as jobs
    from core.transcriber import Transcriber

    if toolkit == "tk":
        import tkinter as tk
        import gui.app as gui_app_mod
        from gui.app import YouTubeTranscriberApp
    else:
        import types
        gui_app_mod = types.SimpleNamespace(start_worker_loop=None)

    _patch_database_path(tmp_db)
    run_out = isolated_out / f"run_{run_tag}"
    run_out.mkdir(parents=True, exist_ok=True)

    # Create job and run transcription in a worker thread via app.jobs persistence
    jid = jobs.create_job(path=str(wav_path), auto_start=False)
    database.update_job_fields(jid, status="running")

    whisper_result: Dict[str, Any] = {}
    worker_done = threading.Event()

    def _log_cb(msg: str) -> None:
        jobs.append_log(jid, str(msg))

    def _progress_cb(data: Any) -> None:
        if isinstance(data, dict):
            jobs.update_progress(jid, data)
        else:
            jobs.update_progress(jid, {"message": str(data)})

    def _worker_fn() -> None:
        t_w0 = time.perf_counter()
        c_w0 = time.process_time()
        tr = Transcriber(
            cli_path=settings.get("whisper_cli", "whisper-cli"),
            model_path=settings.get("whisper_model", ""),
            language=settings.get("whisper_language", "portuguese"),
            threads=int(settings.get("whisper_threads", "0") or 0),
            beam_size=int(settings.get("whisper_beam_size", "1") or 1),
            best_of=int(settings.get("whisper_best_of", "1") or 1),
            use_gpu=settings.get("whisper_use_gpu", "1") == "1",
            logger=_log_cb,
            progress_callback=_progress_cb,
            long_audio_threshold_seconds=float(
                settings.get("whisper_long_audio_threshold_seconds", "600") or 600
            ),
            chunk_seconds=float(settings.get("whisper_chunk_seconds", "300") or 300),
            chunk_overlap_seconds=float(
                settings.get("whisper_chunk_overlap_seconds", "5") or 5
            ),
            prefer_silence_chunks=settings.get("whisper_prefer_silence_chunks", "1") != "0",
            silence_search_seconds=float(
                settings.get("whisper_chunk_silence_search_seconds", "15") or 15
            ),
            vad_enabled=settings.get("whisper_vad_enabled", "1") != "0",
            vad_model_path=settings.get("whisper_vad_model", ""),
            max_context=int(settings.get("whisper_max_context", "0") or 0),
            suppress_nst=settings.get("whisper_suppress_nst", "1") != "0",
            ffmpeg_path=settings.get("ffmpeg_path", "ffmpeg"),
        )
        txt_path = tr.transcribe(str(wav_path), output_dir=str(run_out))
        t_w1 = time.perf_counter()
        c_w1 = time.process_time()
        text = Path(txt_path).read_text(encoding="utf-8", errors="replace") if txt_path and os.path.isfile(txt_path) else ""
        whisper_result.update(
            {
                "ok": bool(txt_path),
                "whisper_wall_s": round(t_w1 - t_w0, 4),
                "worker_python_cpu_s": round(c_w1 - c_w0, 4),
                "text_sha256": _sha256_text(text),
                "text_chars": len(text),
                "segments_count": len(tr.last_segments or []),
                "error": tr.last_error,
                "backend": getattr(tr, "backend", None),
            }
        )
        database.update_job_fields(jid, status="done" if txt_path else "failed")
        worker_done.set()

    orig_start = jobs.start_worker_loop
    orig_gui_start = gui_app_mod.start_worker_loop
    jobs.start_worker_loop = lambda: None
    gui_app_mod.start_worker_loop = lambda: None
    t_total0 = time.perf_counter()
    c_total0 = time.process_time()

    poll_wall_ms: List[float] = []
    event_lag_ms: List[float] = []
    poll_count = 0

    try:
        worker_thread = threading.Thread(target=_worker_fn, daemon=True)
        if gui_enabled and toolkit == "qt":
            database.update_job_fields(jid, executor_pid=os.getpid())
            app, window = _open_qt_window()
            page = window.navigate("new_transcription")
            poll_wall_ms = _time_qt_updates(page)
            _qt_until(app, lambda: page.current == jid)
            lag = _QtLag()
            worker_thread.start()
            _qt_until(app, worker_done.is_set, timeout=3600)
            worker_thread.join()
            event_lag_ms = lag.stop()
            poll_count = len(poll_wall_ms)
            _qt_until(app, lambda: page._reported)
            _close_qt_window(app, window)
        elif gui_enabled:
            root = tk.Tk()
            app = YouTubeTranscriberApp(root)
            app.active_job_id = jid
            app._stats_output_dir = str(run_out)
            app._stats_disk_baseline_mb = 0.0

            last_tick = {"t": time.perf_counter()}
            tick_state: Dict[str, Any] = {"after_id": None}

            def _tick_50ms():
                now = time.perf_counter()
                event_lag_ms.append(max(0.0, (now - last_tick["t"]) * 1000.0 - 50.0))
                last_tick["t"] = now
                if not worker_done.is_set():
                    tick_state["after_id"] = root.after(50, _tick_50ms)

            tick_state["after_id"] = root.after(50, _tick_50ms)
            worker_thread.start()
            next_poll = time.perf_counter()
            while not worker_done.is_set():
                now = time.perf_counter()
                if now >= next_poll:
                    tp0 = time.perf_counter()
                    job = jobs.get_job(jid)
                    if job and job.progress:
                        app._apply_progress_state(job.progress)
                    if job:
                        app._refresh_general_stats(job)
                    root.update_idletasks()
                    poll_wall_ms.append((time.perf_counter() - tp0) * 1000.0)
                    poll_count += 1
                    next_poll = now + 0.2
                root.update()
                time.sleep(0.01)
            worker_thread.join()
            if tick_state["after_id"] is not None:
                try:
                    root.after_cancel(tick_state["after_id"])
                except Exception:
                    pass
            root.destroy()
        else:
            worker_thread.start()
            worker_thread.join()
    finally:
        jobs.start_worker_loop = orig_start
        gui_app_mod.start_worker_loop = orig_gui_start

    t_total1 = time.perf_counter()
    c_total1 = time.process_time()
    final_job = jobs.get_job(jid)
    log_tail_len = len(final_job.log_tail or "") if final_job else 0

    # Clean up generated txt/srt inside run_out
    shutil.rmtree(run_out, ignore_errors=True)

    return {
        "run_tag": run_tag,
        "gui_enabled": gui_enabled,
        "total_wall_s": round(t_total1 - t_total0, 4),
        "total_python_cpu_s": round(c_total1 - c_total0, 4),
        "poll_count": poll_count,
        "poll_wall_ms": _percentiles(poll_wall_ms),
        "tk_50ms_event_lag_ms": _percentiles(event_lag_ms),
        "final_log_tail_len": log_tail_len,
        **whisper_result,
    }


MODES = ("off", "tk", "qt")
# Each mode starts, ends and stays in the middle the same number of times.
ORDERS = (("off", "tk", "qt"), ("tk", "qt", "off"), ("qt", "off", "tk"),
          ("qt", "tk", "off"), ("off", "qt", "tk"), ("tk", "off", "qt"))


def _temperatures() -> Tuple[Optional[float], Optional[float]]:
    cpu = None
    for zone in Path("/sys/class/thermal").glob("thermal_zone*"):
        try:
            if (zone / "type").read_text().strip() == "x86_pkg_temp":
                cpu = int((zone / "temp").read_text()) / 1000.0
        except OSError:
            pass
    return cpu, _nvidia("temperature.gpu")


def _nvidia(field: str) -> Optional[float]:
    try:
        text = subprocess.check_output(["nvidia-smi", f"--query-gpu={field}", "--format=csv,noheader,nounits"],
                                       text=True, timeout=10)
        return float(text.splitlines()[0])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def _frequencies() -> Tuple[Optional[float], Optional[float]]:
    values = []
    for path in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_cur_freq"):
        try:
            values.append(int(path.read_text()) / 1000.0)
        except (OSError, ValueError):
            pass
    return (sum(values) / len(values) if values else None), _nvidia("clocks.sm")


def _cool_down(target: Tuple[Optional[float], Optional[float]], limit: float = 600.0) -> Dict[str, Any]:
    """Waits for the reference temperature, 3 C at most above it."""
    t0 = time.perf_counter()
    while True:
        now = _temperatures()
        inside = all(value is None or wanted is None or value <= wanted + 3 for value, wanted in zip(now, target))
        waited = time.perf_counter() - t0
        if inside or waited > limit:
            return {"waited_s": round(waited, 1), "start_c": now, "inside_range": inside}
        time.sleep(3)


def _three_mode_summary(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Medians and the plan's rule: above 10% of frequency difference, or out of range, nothing is concluded."""
    def values(mode, key):
        return [run[key] for run in runs if run["mode"] == mode and run.get(key) is not None]

    summary: Dict[str, Any] = {"modes": {}}
    for mode in MODES:
        summary["modes"][mode] = {
            key: round(statistics.median(found), 3) if (found := values(mode, key)) else None
            for key in ("whisper_wall_s", "total_wall_s", "total_python_cpu_s", "cpu_mhz", "gpu_mhz")}
    base = summary["modes"]["off"]
    for mode in ("tk", "qt"):
        summary["modes"][mode]["whisper_delta_pct"] = round(
            (summary["modes"][mode]["whisper_wall_s"] / base["whisper_wall_s"] - 1) * 100, 2)
    spread = {}
    for key in ("cpu_mhz", "gpu_mhz"):
        means = [statistics.mean(found) for mode in MODES if (found := values(mode, key))]
        spread[key] = round((max(means) / min(means) - 1) * 100, 2) if means else None
    summary["frequency_spread_pct"] = spread
    summary["all_outputs_identical_sha256"] = len({run["text_sha256"] for run in runs}) == 1
    summary["conclusive"] = (all(run["inside_range"] for run in runs)
                             and all(value is None or value <= 10 for value in spread.values()))
    return summary


def _child(tmp_path: Path, source_db: Path, tag: str, extra: List[str]) -> Dict[str, Any]:
    """One measurement in a new process, with its own copy of the database."""
    data = tmp_path / tag
    data.mkdir()
    shutil.copy2(source_db, data / "youtube_transcriber.db")
    env = {**os.environ, "YT_TRANSCRIBER_DATA_DIR": str(data)}
    out = data / "result.json"
    subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--child-out", str(out), *extra],
                   env=env, check=True, stdout=subprocess.DEVNULL)
    result = json.loads(out.read_text(encoding="utf-8"))
    shutil.rmtree(data, ignore_errors=True)
    return result


def run_child(args) -> int:
    from config import Config

    db, out = Path(Config().db_path), Path(Config().data_dir) / "output"
    out.mkdir(exist_ok=True)
    if args.child_suite == "tk":
        result = run_gui_tk_suite(db, out, n_cycles=args.cycles)
    elif args.child_suite == "qt":
        result = run_gui_qt_suite(db, out, n_cycles=args.cycles)
    elif args.child_suite == "library":
        result = run_qt_library_suite(db, args.items)
    else:
        settings = json.loads(Path(args.settings).read_text(encoding="utf-8"))
        result = run_whisper_gui_pair(db, out, Path(args.wav), settings, args.child_mode != "off", "run",
                                      toolkit="qt" if args.child_mode == "qt" else "tk")
    Path(args.child_out).write_text(json.dumps(result), encoding="utf-8")
    return 0


def run_three_modes(tmp_path: Path, db: Path, wav: Path, settings: Dict[str, str], rounds: int) -> Dict[str, Any]:
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps(settings), encoding="utf-8")

    def one(mode, tag):
        samples: List[Tuple[Optional[float], Optional[float]]] = []
        heat: List[Tuple[Optional[float], Optional[float]]] = []
        done = threading.Event()

        def watch():
            while not done.wait(1.0):
                samples.append(_frequencies())
                heat.append(_temperatures())

        watcher = threading.Thread(target=watch)
        watcher.start()
        try:
            run = _child(tmp_path, db, tag, ["--child-mode", mode, "--wav", str(wav), "--settings", str(settings_file)])
        finally:
            done.set()
            watcher.join()
        for i, key in enumerate(("cpu_mhz", "gpu_mhz")):
            found = [sample[i] for sample in samples if sample[i] is not None]
            run[key] = round(statistics.mean(found), 1) if found else None
        run["peak_c"] = [max((h[i] for h in heat if h[i] is not None), default=None) for i in (0, 1)]
        return run

    one("off", "warmup")
    time.sleep(45)
    target = _temperatures()
    runs = []
    for index in range(rounds):
        for mode in ORDERS[index % len(ORDERS)]:
            start = _cool_down(target)
            run = {"mode": mode, "round": index + 1, **start, **one(mode, f"r{index}{mode}")}
            runs.append(run)
            print(json.dumps({k: run[k] for k in ("mode", "round", "waited_s", "inside_range", "whisper_wall_s", "backend")}),
                  file=sys.stderr, flush=True)
    return {"reference_c": target, "runs": runs, "summary": _three_mode_summary(runs)}


def main_qt09(args) -> int:
    from config import Config

    real_db = Path(Config().db_path)
    before = _sha256_file(real_db)
    work_parent = Path(args.work_root).expanduser()
    work_parent.mkdir(parents=True, exist_ok=True)
    if _filesystem_type(work_parent) == "tmpfs":
        raise RuntimeError("work-root must be on the same kind of disk as the real database")
    settings = _read_real_settings(real_db)
    results: Dict[str, Any] = {"environment": _collect_environment_info(work_parent, real_db)}
    with tempfile.TemporaryDirectory(prefix="gui_qt_009_", dir=str(work_parent)) as tmp:
        tmp_path = Path(tmp)
        db = tmp_path / "sanitized.db"
        source = sqlite3.connect(f"file:{real_db}?mode=ro", uri=True)
        copy = sqlite3.connect(str(db))
        source.backup(copy)
        source.close()
        copy.close()
        _sanitize_temp_db(db, tmp_path / "output")
        if args.qt_suite:
            for kind in ("tk", "qt"):
                results[kind] = [_child(tmp_path, db, f"{kind}{i}", ["--child-suite", kind, "--cycles", str(args.cycles)])
                                 for i in range(3)]
            for items in (1000, 10000):
                results[f"library_{items}"] = _child(tmp_path, db, f"lib{items}",
                                                     ["--child-suite", "library", "--items", str(items)])
        if args.three_modes:
            media = Path(args.media) if args.media else _find_media_by_duration(Path(settings.get("output_dir", "")), 1539.0, 20.0)
            if media is None:
                raise RuntimeError("Reference media not found; pass --media")
            wav = tmp_path / "sample.wav"
            seconds = args.short_seconds if args.three_modes == "short" else None
            duration, sha = _prepare_wav_sample(settings.get("ffmpeg_path") or "ffmpeg", media, wav, duration_seconds=seconds)
            results["media"] = {"duration_s": duration, "sha256": sha}
            results["three_modes"] = run_three_modes(tmp_path, db, wav, settings, args.rounds)
    results["real_db_unchanged_sha256"] = before == _sha256_file(real_db)
    payload = json.dumps(results, indent=2, ensure_ascii=False)
    if args.json_out:
        Path(args.json_out).write_text(payload, encoding="utf-8")
    print(payload)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Isolated GUI & jobs baseline benchmark")
    parser.add_argument(
        "--work-root",
        default=str(Path.home() / ".cache" / "down-youtube-bench"),
        help="Parent directory on ext4 for temporary benchmark files (never tmpfs)",
    )
    parser.add_argument("--cycles", type=int, default=200, help="Cycles per microbenchmark scenario")
    parser.add_argument("--short-pairs", type=int, default=3, help="Alternating short-sample pairs (3-5)")
    parser.add_argument("--short-seconds", type=float, default=120.0, help="Short sample duration in seconds (60-180)")
    parser.add_argument("--skip-whisper", action="store_true", help="Skip real Whisper transcription pairs")
    parser.add_argument("--skip-long", action="store_true", help="Skip the 1539s long-media pair")
    parser.add_argument("--json-out", default="", help="Optional path to write full JSON output")
    parser.add_argument("--qt-suite", action="store_true", help="QT-09: window measurements, Tkinter and PySide6")
    parser.add_argument("--three-modes", choices=("short", "long"), help="QT-09: no interface, Tkinter and PySide6")
    parser.add_argument("--rounds", type=int, default=3, help="Runs of each mode (at least 3)")
    parser.add_argument("--media", default="", help="Reference media, instead of the 1539 s one in output_dir")
    for hidden in ("--child-out", "--child-suite", "--child-mode", "--wav", "--settings"):
        parser.add_argument(hidden, default="", help=argparse.SUPPRESS)
    parser.add_argument("--items", type=int, default=0, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child_out:
        return run_child(args)
    if args.qt_suite or args.three_modes:
        return main_qt09(args)

    from config import Config

    real_db = Config().db_path
    real_db_sha_before = _sha256_file(real_db) if real_db.is_file() else ""
    work_parent = Path(args.work_root).expanduser()
    work_parent.mkdir(parents=True, exist_ok=True)

    fs_type = _filesystem_type(work_parent)
    if fs_type == "tmpfs":
        raise RuntimeError(f"work-root {work_parent} is on tmpfs; must be ext4/same disk as real DB")

    settings = _read_real_settings(real_db)
    env_info = _collect_environment_info(work_parent, real_db)

    results: Dict[str, Any] = {
        "environment": env_info,
        "whisper_config": {
            "model_name": Path(settings.get("whisper_model", "")).name if settings.get("whisper_model") else "",
            "vad_enabled": settings.get("whisper_vad_enabled", "1"),
            "vad_model_name": Path(settings.get("whisper_vad_model", "")).name if settings.get("whisper_vad_model") else "",
            "language": settings.get("whisper_language", "portuguese"),
            "threads": settings.get("whisper_threads", "0"),
            "use_gpu": settings.get("whisper_use_gpu", "1"),
            "long_audio_threshold_s": settings.get("whisper_long_audio_threshold_seconds", "600"),
            "chunk_seconds": settings.get("whisper_chunk_seconds", "300"),
            "chunk_overlap_seconds": settings.get("whisper_chunk_overlap_seconds", "5"),
            "theme": settings.get("theme", "Light (Custom)"),
        },
        "db_scenarios": {},
        "gui_tk_suite": {},
        "whisper_short_pairs": [],
        "whisper_long_pair": [],
        "isolation_check": {},
    }

    with tempfile.TemporaryDirectory(prefix="gui_perf_001_", dir=str(work_parent)) as tmp_dir:
        tmp_path = Path(tmp_dir)
        iso_out = tmp_path / "output"
        iso_out.mkdir(parents=True, exist_ok=True)

        # Scenario A: Empty DB
        empty_db = tmp_path / "empty.db"
        results["db_scenarios"]["empty"] = run_sql_and_contention_suite(empty_db, "empty", n_cycles=args.cycles)

        # Scenario B: Sanitized copy of real DB
        sanitized_db = tmp_path / "sanitized.db"
        if real_db.is_file():
            shutil.copy2(real_db, sanitized_db)
            _sanitize_temp_db(sanitized_db, iso_out)
        results["db_scenarios"]["sanitized_copy"] = run_sql_and_contention_suite(
            sanitized_db, "sanitized_copy", n_cycles=args.cycles
        )

        # Scenario C: Synthetic 1000-video DB (exposes O(N_videos) scan in init_database)
        synth_db = tmp_path / "synthetic_1000.db"
        shutil.copy2(empty_db, synth_db)
        _populate_synthetic_db(synth_db, n_videos=1000)
        results["db_scenarios"]["synthetic_1000_videos"] = run_sql_and_contention_suite(
            synth_db, "synthetic_1000_videos", n_cycles=args.cycles
        )

        # GUI Tkinter suite on sanitized copy
        results["gui_tk_suite"] = run_gui_tk_suite(sanitized_db, iso_out, n_cycles=args.cycles)

        # Whisper two-level benchmark
        if not args.skip_whisper:
            real_out = Path(settings.get("output_dir", "")) if settings.get("output_dir") else Path()
            long_src = _find_media_by_duration(real_out, 1539.0, tol_seconds=20.0)
            if long_src is None:
                results["whisper_skipped_reason"] = "1539s reference media not found in configured output_dir"
            else:
                ffmpeg_bin = settings.get("ffmpeg_path") or "ffmpeg"
                warmup_wav = tmp_path / "warmup_15s.wav"
                short_wav = tmp_path / f"sample_short_{int(args.short_seconds)}s.wav"
                _prepare_wav_sample(ffmpeg_bin, long_src, warmup_wav, duration_seconds=15.0)
                short_dur, short_sha = _prepare_wav_sample(
                    ffmpeg_bin, long_src, short_wav, duration_seconds=args.short_seconds
                )
                results["short_media_meta"] = {"duration_s": short_dur, "sha256": short_sha}

                # Warmup (discarded from statistics)
                _ = run_whisper_gui_pair(sanitized_db, iso_out, warmup_wav, settings, False, "warmup")

                # Level 1: alternating short pairs (OFF/ON, ON/OFF, OFF/ON, ...)
                for p_idx in range(args.short_pairs):
                    order = (False, True) if (p_idx % 2 == 0) else (True, False)
                    for gui_on in order:
                        tag = f"short_p{p_idx+1}_{'on' if gui_on else 'off'}"
                        r = run_whisper_gui_pair(sanitized_db, iso_out, short_wav, settings, gui_on, tag)
                        results["whisper_short_pairs"].append(r)

                # Summarize short pairs
                off_w = [r["whisper_wall_s"] for r in results["whisper_short_pairs"] if not r["gui_enabled"]]
                on_w = [r["whisper_wall_s"] for r in results["whisper_short_pairs"] if r["gui_enabled"]]
                off_t = [r["total_wall_s"] for r in results["whisper_short_pairs"] if not r["gui_enabled"]]
                on_t = [r["total_wall_s"] for r in results["whisper_short_pairs"] if r["gui_enabled"]]
                hashes = {r["text_sha256"] for r in results["whisper_short_pairs"]}
                med_off_w = statistics.median(off_w) if off_w else 0.0
                med_on_w = statistics.median(on_w) if on_w else 0.0
                med_off_t = statistics.median(off_t) if off_t else 0.0
                med_on_t = statistics.median(on_t) if on_t else 0.0
                results["whisper_short_summary"] = {
                    "pairs": args.short_pairs,
                    "whisper_wall_off_median_s": round(med_off_w, 4),
                    "whisper_wall_on_median_s": round(med_on_w, 4),
                    "whisper_delta_pct": round(((med_on_w - med_off_w) / med_off_w) * 100.0, 2) if med_off_w else 0.0,
                    "total_wall_off_median_s": round(med_off_t, 4),
                    "total_wall_on_median_s": round(med_on_t, 4),
                    "total_delta_pct": round(((med_on_t - med_off_t) / med_off_t) * 100.0, 2) if med_off_t else 0.0,
                    "all_outputs_identical_sha256": len(hashes) == 1,
                }

                # Level 2: 1 long pair on 1539s media (exercises >600s chunking + long log)
                if not args.skip_long:
                    long_wav = tmp_path / "sample_long_1539s.wav"
                    long_dur, long_sha = _prepare_wav_sample(ffmpeg_bin, long_src, long_wav, duration_seconds=None)
                    results["long_media_meta"] = {"duration_s": long_dur, "sha256": long_sha}
                    for gui_on in (False, True):
                        tag = f"long_{'on' if gui_on else 'off'}"
                        r = run_whisper_gui_pair(sanitized_db, iso_out, long_wav, settings, gui_on, tag)
                        results["whisper_long_pair"].append(r)

    real_db_sha_after = _sha256_file(real_db) if real_db.is_file() else ""
    results["isolation_check"] = {
        "real_db_unchanged_sha256": real_db_sha_before == real_db_sha_after,
        "real_db_sha256": real_db_sha_before,
        "bench_fs": fs_type,
    }

    payload = json.dumps(results, indent=2, ensure_ascii=False)
    if args.json_out:
        Path(args.json_out).write_text(payload, encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
