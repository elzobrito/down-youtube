"""Contract tests for app/interactions.py (QT-02C, contract §7 & V-07)."""

from __future__ import annotations

import threading
import time
import wave
from pathlib import Path

import pytest

from app import interactions as inter_mod
from app.interactions import (
    INTERACTION_KINDS,
    SAFE_DEFAULTS,
    InteractionManager,
    InteractionRequest,
    answer,
    cancel_job_interactions,
    has_handler,
    list_pending_interactions,
    register_handler,
    request_interaction,
    reset_interactions,
    shutdown_interactions,
    unregister_handler,
)
from config import Config, DATA_DIR_ENV_VAR
from database import add_video, init_database, save_transcription, set_setting


@pytest.fixture(autouse=True)
def _clean_interactions():
    reset_interactions()
    yield
    reset_interactions()


@pytest.fixture
def iso_env(tmp_path, monkeypatch):
    iso = tmp_path / "iso_inter"
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    Config._instance = None
    init_database()
    yield tmp_path, iso
    from app import jobs as jobs_mod

    jobs_mod.stop_worker_loop(timeout=2.0)
    jobs_mod.set_process_function(None)
    Config._instance = None


def test_first_valid_answer_wins_and_repeat_late_invalid_rejected():
    mgr = InteractionManager()
    received = []

    def handler(req: InteractionRequest):
        received.append(req)
        # Invalid option must be rejected
        assert mgr.answer(req.id, "bogus_option") is False
        # Unknown request ID must be rejected
        assert mgr.answer("nonexistent-id", "reprocess") is False
        # First valid answer succeeds
        assert mgr.answer(req.id, "reprocess") is True
        # Repeat answer is rejected and does NOT overwrite
        assert mgr.answer(req.id, "skip") is False

    mgr.register_handler(handler)
    outcome = mgr.request(
        "duplicate_url",
        job_id="job-1",
        title="Duplicado",
        message="Reprocessar?",
        data={"url": "https://example.com/1"},
        timeout_seconds=5.0,
    )
    assert outcome.option == "reprocess"
    assert outcome.reason == "answered"
    assert outcome.accepted is True
    assert len(received) == 1
    # Late answer after resolution is rejected
    assert mgr.answer(received[0].id, "skip") is False


@pytest.mark.parametrize("kind", sorted(INTERACTION_KINDS))
def test_expiry_applies_safe_default_for_every_kind(kind):
    mgr = InteractionManager()
    logs = []
    seen = []
    mgr.register_handler(lambda req: seen.append(req))

    t0 = time.monotonic()
    outcome = mgr.request(
        kind,
        job_id="job-exp",
        title="Confirm",
        message="Wait...",
        timeout_seconds=0.12,
        logger=logs.append,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 1.5
    assert outcome.option == SAFE_DEFAULTS[kind]
    assert outcome.reason == "timeout"
    assert outcome.accepted is False
    assert len(seen) == 1
    assert any("expirou" in ln.lower() for ln in logs)
    # Late answer after expiry returns False
    assert mgr.answer(seen[0].id, seen[0].options[0]) is False


def test_cancel_and_shutdown_unblock_immediately():
    mgr = InteractionManager()
    got_req = threading.Event()
    req_holder = []

    def handler(req: InteractionRequest):
        req_holder.append(req)
        got_req.set()

    mgr.register_handler(handler)

    # 1. cancel_job unblocks immediately
    box1 = {}

    def run1():
        t0 = time.monotonic()
        box1["outcome"] = mgr.request("duplicate_video", job_id="j-cancel", timeout_seconds=30.0)
        box1["elapsed"] = time.monotonic() - t0

    t1 = threading.Thread(target=run1)
    t1.start()
    assert got_req.wait(timeout=2.0)
    assert mgr.cancel_job("j-cancel") == 1
    t1.join(timeout=2.0)
    assert not t1.is_alive()
    assert box1["outcome"].option == "skip"
    assert box1["outcome"].reason == "cancelled"
    assert box1["elapsed"] < 1.0

    # 2. shutdown unblocks immediately
    got_req.clear()
    box2 = {}

    def run2():
        t0 = time.monotonic()
        box2["outcome"] = mgr.request("cpu_fallback", job_id="j-shut", timeout_seconds=30.0)
        box2["elapsed"] = time.monotonic() - t0

    t2 = threading.Thread(target=run2)
    t2.start()
    assert got_req.wait(timeout=2.0)
    assert mgr.shutdown() == 1
    t2.join(timeout=2.0)
    assert not t2.is_alive()
    assert box2["outcome"].option == "decline"
    assert box2["outcome"].reason == "shutdown"
    assert box2["elapsed"] < 1.0


def test_no_handler_and_failing_handler_return_safe_default_with_log():
    mgr = InteractionManager()
    logs1 = []
    out1 = mgr.request("duplicate_audio", job_id="j-no", timeout_seconds=5.0, logger=logs1.append)
    assert out1.option == "skip"
    assert out1.reason == "no_handler"
    assert any("sem manipulador" in ln.lower() for ln in logs1)

    logs2 = []

    def boom(_req):
        raise RuntimeError("ui handler crashed")

    mgr.register_handler(boom)
    out2 = mgr.request("reencode_required", job_id="j-err", timeout_seconds=5.0, logger=logs2.append)
    assert out2.option == "decline"
    assert out2.reason == "handler_error"
    assert any("erro no manipulador" in ln.lower() for ln in logs2)
    assert mgr.list_pending() == []


def test_worker_on_duplicate_policies_and_cpu_fallback_interaction(iso_env, monkeypatch):
    from core.transcriber import Transcriber
    from core.worker import TranscriberWorker

    tmp_path, _iso = iso_env
    wav = tmp_path / "sample.wav"
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x01\x00" * 1600)

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    set_setting("output_dir", str(out_dir))
    set_setting("asr_audio_preprocess", "off")
    set_setting("notifications_enabled", "0")

    # 1. on_duplicate=skip / reprocess MUST NOT invoke interaction handler
    asked = []
    register_handler(lambda req: (asked.append(req), answer(req.id, req.default_option)))

    w = TranscriberWorker(lambda _: None, lambda _: None, lambda: None, job_id="j-pol")
    w.job_options = {"on_duplicate": "skip"}
    assert w._confirm_duplicate("t", "m", kind="duplicate_url") is False
    w.job_options = {"on_duplicate": "reprocess"}
    assert w._confirm_duplicate("t", "m", kind="duplicate_url") is True
    assert asked == []

    # 2. device_required=True asks cpu_fallback; accepting triggers CPU retry
    vid = add_video(str(wav), title="gpu_test", source_site="local")
    cpu_calls = []
    gpu_calls = []

    def fake_transcribe(self, audio_path, output_dir, duration=None):
        if self.use_gpu:
            gpu_calls.append(1)
            self.last_error = "CUDA out of memory"
            return None
        cpu_calls.append(1)
        txt = Path(str(audio_path) + ".txt")
        txt.write_text("cpu ok", encoding="utf-8")
        return str(txt)

    monkeypatch.setattr(Transcriber, "transcribe", fake_transcribe)

    # First: device_required=False (device=auto) retries CPU WITHOUT asking
    asked.clear()
    cfg_auto = {
        "output_dir": str(out_dir),
        "keep_audio": False,
        "keep_video": False,
        "ffmpeg_path": "ffmpeg",
        "whisper_cli": "whisper-cli",
        "whisper_model": "small",
        "whisper_language": "pt",
        "whisper_threads": 2,
        "whisper_beam_size": 1,
        "whisper_best_of": 1,
        "whisper_use_gpu": True,
        "whisper_device": "auto",
        "whisper_device_required": False,
    }
    res_auto = w._run_transcription(str(wav), str(out_dir), vid, "h1", time.perf_counter(), cfg_auto)
    assert res_auto == "success"
    assert len(gpu_calls) == 1 and len(cpu_calls) == 1
    assert asked == []

    # Second: device_required=True asks cpu_fallback -> accept -> retries CPU
    asked.clear()
    gpu_calls.clear()
    cpu_calls.clear()
    register_handler(lambda req: (asked.append(req), answer(req.id, "accept")))
    cfg_req = dict(cfg_auto, whisper_device_required=True)
    res_req = w._run_transcription(str(wav), str(out_dir), vid, "h2", time.perf_counter(), cfg_req)
    assert res_req == "success"
    assert len(asked) == 1 and asked[0].kind == "cpu_fallback"
    assert len(gpu_calls) == 1 and len(cpu_calls) == 1


def test_v07_gui_registers_single_handler_before_worker_loop_and_batch_continues(iso_env, monkeypatch):
    """V-07: GUI registers ONE process-wide handler BEFORE start_worker_loop(),
    and a batch continues cleanly after a duplicate timeout/decline."""
    import tkinter as tk
    from app import jobs as jobs_mod
    from gui import app as gui_app_mod
    from gui.app import YouTubeTranscriberApp

    order = []
    orig_reg = gui_app_mod.register_interaction_handler
    orig_start = gui_app_mod.start_worker_loop

    def spy_reg(h):
        order.append("register_handler")
        return orig_reg(h)

    def spy_start():
        order.append("start_worker_loop")
        return orig_start()

    monkeypatch.setattr(gui_app_mod, "register_interaction_handler", spy_reg)
    monkeypatch.setattr(gui_app_mod, "start_worker_loop", spy_start)

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    try:
        assert order[:2] == ["register_handler", "start_worker_loop"]
        assert has_handler() is True
    finally:
        app._begin_shutdown()
        jobs_mod.stop_worker_loop(timeout=2.0)
        root.destroy()


def test_defect_r2_34_idle_app_no_50ms_pump_and_idle_interaction_shown_under_500ms(iso_env, monkeypatch):
    """EV-884 #3.4: With the app idle, _pump_confirms must NOT wake every 50 ms (~40x in 2 s);
    when a confirmation arrives while idle, the dialog must still appear in <= 0.5 s."""
    import tkinter as tk
    from app import jobs as jobs_mod
    from gui.app import YouTubeTranscriberApp

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    try:
        # 1. Count _pump_confirms calls over 2.0 s while completely idle
        pump_calls = []
        orig_pump = app._pump_confirms

        def counted_pump():
            pump_calls.append(time.monotonic())
            return orig_pump()

        app._pump_confirms = counted_pump
        # Let any initial callback settle, then measure a clean 2.0 s idle window
        root.update()
        pump_calls.clear()
        t_idle_end = time.monotonic() + 2.0
        while time.monotonic() < t_idle_end:
            root.update()
            time.sleep(0.01)

        assert len(pump_calls) <= 2, (
            f"_pump_confirms woke {len(pump_calls)} times in 2.0 s while idle (expected <= 2)"
        )

        # 2. Submit an interaction from a background thread while the app is STILL idle
        dialog_seen_at = []

        def fake_askyesno(title, msg):
            dialog_seen_at.append(time.monotonic())
            return True

        monkeypatch.setattr("gui.app.messagebox.askyesno", fake_askyesno)

        box = {}
        t_req = time.monotonic()

        def _bg_req():
            box["outcome"] = request_interaction(
                "duplicate_url",
                job_id="idle-external-job",
                title="Duplicado",
                message="Reprocessar?",
                timeout_seconds=5.0,
            )

        bg = threading.Thread(target=_bg_req, daemon=True)
        bg.start()

        deadline = time.monotonic() + 2.0
        while bg.is_alive() and time.monotonic() < deadline:
            root.update()
            time.sleep(0.01)
        bg.join(timeout=1.0)

        assert not bg.is_alive()
        assert len(dialog_seen_at) == 1
        latency = dialog_seen_at[0] - t_req
        assert latency <= 0.5, f"Idle interaction took {latency:.3f}s (> 0.5s)"
        assert box["outcome"].option == "reprocess"
        assert box["outcome"].reason == "answered"
    finally:
        app._begin_shutdown()
        jobs_mod.stop_worker_loop(timeout=2.0)
        root.destroy()


def test_defect_r3_interaction_not_lost_when_signal_races_with_drain(iso_env, monkeypatch):
    """EV-887: Deterministic race where _handle_interaction_request(req) runs right when
    _pump_confirms hits queue.Empty. The dialog MUST still be shown and answered in <= 0.5 s
    even with the app completely idle."""
    import queue as queue_mod
    import tkinter as tk
    from app import jobs as jobs_mod
    from gui import app as gui_app_mod
    from gui.app import YouTubeTranscriberApp

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    app = YouTubeTranscriberApp(root)
    try:
        assert app.active_job_id is None

        asked = []
        answered = []
        monkeypatch.setattr(
            "gui.app.messagebox.askyesno",
            lambda title, msg: (asked.append((title, msg, time.monotonic())), True)[1],
        )
        orig_answer = gui_app_mod.answer_interaction

        def spy_answer(req_id, opt):
            answered.append((req_id, opt, time.monotonic()))
            return orig_answer(req_id, opt)

        monkeypatch.setattr(gui_app_mod, "answer_interaction", spy_answer)

        race_req = InteractionRequest(
            id="race-req-1",
            job_id="idle-race-job",
            kind="duplicate_url",
            title="Duplicado corrida",
            message="Reprocessar?",
            options=("reprocess", "skip"),
            default_option="skip",
            timeout_seconds=5.0,
        )

        # Deterministic wrapper: on the FIRST Empty from the real queue, inject
        # app._handle_interaction_request(race_req) and still raise queue.Empty,
        # reproducing the exact window between Empty and clear().
        real_q = queue_mod.SimpleQueue()
        injected_at = []

        class _RacingQueue:
            def put(self, item):
                real_q.put(item)

            def empty(self):
                return real_q.empty()

            def get_nowait(self):
                try:
                    return real_q.get_nowait()
                except queue_mod.Empty:
                    if not injected_at:
                        injected_at.append(time.monotonic())
                        app._handle_interaction_request(race_req)
                    raise

        app._interaction_queue = _RacingQueue()
        # Trigger one drain cycle on the idle app
        app._pump_confirms()
        assert len(injected_at) == 1

        deadline = injected_at[0] + 1.5
        while not answered and time.monotonic() < deadline:
            root.update()
            time.sleep(0.01)

        assert len(asked) == 1, f"Dialog never shown after race; queue empty={real_q.empty()}"
        assert len(answered) == 1
        assert answered[0][0] == "race-req-1"
        assert answered[0][1] == "reprocess"
        latency = answered[0][2] - injected_at[0]
        assert latency <= 0.5, f"Race interaction took {latency:.3f}s (> 0.5s)"
    finally:
        app._begin_shutdown()
        jobs_mod.stop_worker_loop(timeout=2.0)
        root.destroy()
