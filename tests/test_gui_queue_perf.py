"""Tkinter responsiveness tests for Download and Queue tabs (GUI-PERF-006)."""

from __future__ import annotations

import threading
import time
import tkinter as tk
from unittest.mock import patch

import pytest

from app import jobs as jobs_mod
from config import Config
from app.queue import add_items as queue_add_items, list_items as queue_list_items
from database import init_database


@pytest.fixture
def tk_app(tmp_path, monkeypatch):
    db = tmp_path / "gui-queue-perf.db"
    cfg = Config()
    monkeypatch.setattr(cfg, "db_path", db)
    monkeypatch.setattr(cfg, "data_dir", tmp_path)
    Config._instance = cfg
    init_database()

    # Prevent background job worker loop from running real downloads during GUI tests
    monkeypatch.setattr("gui.app.start_worker_loop", lambda: None)
    monkeypatch.setattr(jobs_mod, "start_worker_loop", lambda: None)
    jobs_mod.stop_worker_loop(timeout=1.0)

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    from gui.app import YouTubeTranscriberApp

    app = YouTubeTranscriberApp(root)
    yield app
    app._begin_shutdown()
    try:
        root.destroy()
    except tk.TclError:
        pass


def test_blocked_network_2s_keeps_tk_responsive_and_prevents_duplicate_jobs(tk_app, monkeypatch):
    started_urls = []
    monkeypatch.setattr(tk_app, "start_urls", lambda urls: started_urls.append(list(urls)))
    monkeypatch.setattr(tk_app, "_is_busy", lambda: False)
    monkeypatch.setattr("gui.tabs.download_tab.messagebox.askyesno", lambda *_a, **_kw: True)

    def slow_playlist(_url, **_kw):
        time.sleep(2.0)
        return [
            {"url": "https://www.youtube.com/watch?v=p1", "title": "P1", "playlist_index": 1},
            {"url": "https://www.youtube.com/watch?v=p2", "title": "P2", "playlist_index": 2},
        ]

    monkeypatch.setattr("app.input_resolution.expand_playlist_entries_with_metadata", slow_playlist)

    tab = tk_app.download_tab
    tab.url_entry.insert(0, "https://www.youtube.com/playlist?list=PLBLOCKED2S")

    # Click Process 3 times rapidly while network is blocked for 2s
    tab._process_single()
    tab._process_single()
    tab._process_single()

    ticks = []
    stop_ticks = {"flag": False, "id": None}

    def tick():
        ticks.append(time.monotonic())
        if not stop_ticks["flag"]:
            stop_ticks["id"] = tk_app.root.after(50, tick)

    stop_ticks["id"] = tk_app.root.after(50, tick)
    deadline = time.monotonic() + 4.0
    while not started_urls and time.monotonic() < deadline:
        tk_app.root.update()
        time.sleep(0.01)
    stop_ticks["flag"] = True
    if stop_ticks["id"] is not None:
        tk_app.root.after_cancel(stop_ticks["id"])

    # Interface stayed responsive throughout the 2s blocked network call
    assert len(ticks) >= 15
    # Repeated clicks never duplicated the job
    assert len(started_urls) == 1
    assert started_urls[0] == [
        "https://www.youtube.com/watch?v=p1",
        "https://www.youtube.com/watch?v=p2",
    ]


def test_cancel_during_blocked_network_discards_stale_results(tk_app, monkeypatch):
    started_urls = []
    monkeypatch.setattr(tk_app, "start_urls", lambda urls: started_urls.append(list(urls)))
    monkeypatch.setattr(tk_app, "_is_busy", lambda: False)
    monkeypatch.setattr("gui.tabs.download_tab.messagebox.askyesno", lambda *_a, **_kw: True)

    entered = threading.Event()
    release = threading.Event()

    def slow_playlist(_url, **_kw):
        entered.set()
        release.wait(timeout=5.0)
        return [{"url": "https://www.youtube.com/watch?v=stale99", "title": "Stale"}]

    monkeypatch.setattr("app.input_resolution.expand_playlist_entries_with_metadata", slow_playlist)

    # 1. DownloadTab cancel discards stale result
    tk_app.download_tab.url_entry.insert(0, "https://www.youtube.com/playlist?list=PLCANCEL")
    tk_app.download_tab._process_single()
    assert entered.wait(timeout=2.0)
    tk_app.cancel_process()
    release.set()

    end = time.monotonic() + 0.25
    while time.monotonic() < end:
        tk_app.root.update()
        time.sleep(0.01)
    assert started_urls == []

    # 2. QueueTab cancel discards stale items
    entered.clear()
    release.clear()
    tk_app.queue_tab.add_url("https://www.youtube.com/playlist?list=PLCANCELQ")
    assert entered.wait(timeout=2.0)
    tk_app.queue_tab.cancel_pending_resolutions()
    release.set()

    end = time.monotonic() + 0.25
    while time.monotonic() < end:
        tk_app.root.update()
        time.sleep(0.01)
    assert queue_list_items(statuses=("draft", "queued", "running", "failed"), limit=10000) == []
    assert len(tk_app.queue_tab.queue_tree.get_children()) == 0


def test_queue_1000_items_keeps_tk_responsive_and_preserves_order(tk_app):
    urls = [f"https://www.youtube.com/watch?v=q{i:04d}" for i in range(1000)]
    done_counts = []
    ticks = []
    stop_ticks = {"flag": False, "id": None}

    def tick():
        ticks.append(time.monotonic())
        if not stop_ticks["flag"]:
            stop_ticks["id"] = tk_app.root.after(20, tick)

    stop_ticks["id"] = tk_app.root.after(20, tick)
    tk_app.queue_tab.import_urls_async(
        urls,
        notify_summary=False,
        on_finished=lambda n: done_counts.append(n),
    )

    deadline = time.monotonic() + 10.0
    while (
        (not done_counts or len(tk_app.queue_tab.queue_tree.get_children()) < 1000)
        and time.monotonic() < deadline
    ):
        tk_app.root.update()
        time.sleep(0.005)
    stop_ticks["flag"] = True
    if stop_ticks["id"] is not None:
        tk_app.root.after_cancel(stop_ticks["id"])

    assert done_counts == [1000]
    assert len(ticks) >= 1
    db_rows = queue_list_items(statuses=("draft", "queued", "running", "failed"), limit=10000)
    assert len(db_rows) == 1000
    assert [j.input_value for j in db_rows] == urls
    tree_children = tk_app.queue_tab.queue_tree.get_children()
    assert len(tree_children) == 1000
    assert tk_app.queue_tab.queue_tree.item(tree_children[0])["values"][0] == urls[0]
    assert tk_app.queue_tab.queue_tree.item(tree_children[-1])["values"][0] == urls[-1]


def test_all_input_kinds_and_close_during_confirm_without_waiting_timeout(tk_app, monkeypatch, tmp_path):
    started_urls = []
    started_local = []
    monkeypatch.setattr(tk_app, "start_urls", lambda urls: started_urls.append(list(urls)))
    monkeypatch.setattr(tk_app, "start_local_file", lambda p: started_local.append(p))
    monkeypatch.setattr(tk_app, "_is_busy", lambda: False)
    monkeypatch.setattr("gui.tabs.download_tab.messagebox.askyesno", lambda *_a, **_kw: True)

    # 1. Single YouTube URL
    tk_app.download_tab.url_entry.insert(0, "https://youtu.be/single01")
    tk_app.download_tab._process_single()
    assert started_urls[-1] == ["https://www.youtube.com/watch?v=single01"]

    # 2. External multi-site URL
    monkeypatch.setattr(
        "app.input_resolution.expand_generic_entries_with_metadata",
        lambda _url, **_kw: [
            {"url": "https://vimeo.com/101"},
            {"url": "https://vimeo.com/102"},
        ],
    )
    tk_app.download_tab.url_entry.insert(0, "https://vimeo.com/album/99")
    tk_app.download_tab._process_single()
    deadline = time.monotonic() + 3.0
    while len(started_urls) < 2 and time.monotonic() < deadline:
        tk_app.root.update()
        time.sleep(0.01)
    assert started_urls[-1] == ["https://vimeo.com/101", "https://vimeo.com/102"]

    # 3. Local file via dialog
    local_f = tmp_path / "clip.mp4"
    local_f.write_bytes(b"mp4")
    monkeypatch.setattr("gui.tabs.download_tab.filedialog.askopenfilename", lambda **_kw: str(local_f))
    tk_app.download_tab._process_local_file()
    assert started_local == [str(local_f)]

    # 4. Closing app while a worker thread waits in _confirm_action returns promptly (not 600s)
    confirm_result = {}
    confirm_started = threading.Event()

    def worker_confirm():
        confirm_started.set()
        t0 = time.monotonic()
        confirm_result["value"] = tk_app._confirm_action("Confirmar", "Reprocessar?")
        confirm_result["elapsed"] = time.monotonic() - t0

    # Do not pump tk_app.root.update() so ask() never displays; close immediately
    t = threading.Thread(target=worker_confirm, daemon=True)
    t.start()
    assert confirm_started.wait(timeout=2.0)
    time.sleep(0.05)
    tk_app._begin_shutdown()
    t.join(timeout=2.0)
    assert not t.is_alive()
    assert confirm_result["value"] is False
    assert confirm_result["elapsed"] < 1.0


def test_queue_external_links_without_network_and_playlist_failure_reported(tk_app, monkeypatch):
    warnings = []
    infos = []
    monkeypatch.setattr("gui.tabs.queue_tab.messagebox.showwarning", lambda title, msg: warnings.append((title, msg)))
    monkeypatch.setattr("gui.tabs.queue_tab.messagebox.showinfo", lambda title, msg: infos.append((title, msg)))

    network_calls = []

    def fail_generic(*_a, **_kw):
        network_calls.append("generic")
        raise AssertionError("Queue must not query network for external links")

    def fail_playlist(*_a, **_kw):
        network_calls.append("playlist")
        return []

    monkeypatch.setattr("app.input_resolution.expand_generic_entries_with_metadata", fail_generic)
    monkeypatch.setattr("app.input_resolution.expand_playlist_entries_with_metadata", fail_playlist)

    # 1. Single external link goes directly to queue without network
    tk_app.queue_tab.add_url("https://vimeo.com/direct-1")
    assert network_calls == []
    assert [j.input_value for j in queue_list_items(statuses=("draft",), limit=1000)] == [
        "https://vimeo.com/direct-1"
    ]

    # 2. Imported list with failing playlist in the middle keeps original link & reports count + failures
    done_counts = []
    bad_pl = "https://www.youtube.com/playlist?list=PLMIDFAIL"
    tk_app.queue_tab.import_urls_async(
        [
            "https://youtu.be/itemA",
            bad_pl,
            "https://vimeo.com/direct-2",
            "https://youtu.be/itemB",
        ],
        notify_summary=True,
        on_finished=lambda n: done_counts.append(n),
    )

    deadline = time.monotonic() + 5.0
    while (not done_counts or len(tk_app.queue_tab.queue_tree.get_children()) < 5) and time.monotonic() < deadline:
        tk_app.root.update()
        time.sleep(0.01)

    assert done_counts == [4]
    assert "generic" not in network_calls
    saved_urls = [j.input_value for j in queue_list_items(statuses=("draft",), limit=1000)]
    assert saved_urls == [
        "https://vimeo.com/direct-1",
        "https://www.youtube.com/watch?v=itemA",
        bad_pl,
        "https://vimeo.com/direct-2",
        "https://www.youtube.com/watch?v=itemB",
    ]
    assert len(warnings) == 1
    assert "4" in warnings[0][1] and "1 falha" in warnings[0][1]


def test_download_restores_buttons_and_keeps_url_when_external_job_starts_during_resolution(tk_app, monkeypatch):
    busy_state = {"busy": False}
    monkeypatch.setattr(tk_app, "_is_busy", lambda: busy_state["busy"])
    monkeypatch.setattr("gui.tabs.download_tab.messagebox.askyesno", lambda *_a, **_kw: True)
    monkeypatch.setattr("gui.app.messagebox.showwarning", lambda *_a, **_kw: None)

    entered = threading.Event()
    release = threading.Event()

    def slow_playlist(_url, **_kw):
        entered.set()
        release.wait(timeout=5.0)
        return [
            {"url": "https://www.youtube.com/watch?v=ext1", "title": "E1"},
            {"url": "https://www.youtube.com/watch?v=ext2", "title": "E2"},
        ]

    monkeypatch.setattr("app.input_resolution.expand_playlist_entries_with_metadata", slow_playlist)

    pl_url = "https://www.youtube.com/playlist?list=PLEXTERNALBUSY"
    tab = tk_app.download_tab
    tab.url_entry.insert(0, pl_url)
    tab._process_single()
    assert entered.wait(timeout=2.0)

    # An external process (CLI/API) starts a job while resolution is in flight
    busy_state["busy"] = True
    release.set()

    deadline = time.monotonic() + 3.0
    while tab._resolving_request_id is not None and time.monotonic() < deadline:
        tk_app.root.update()
        time.sleep(0.01)
    tk_app.root.update()

    # Buttons must be restored and URL preserved in entry
    assert str(tab.btn_process["state"]) == str(tk.NORMAL)
    assert str(tab.btn_local["state"]) == str(tk.NORMAL)
    assert str(tab.btn_cancel["state"]) == str(tk.DISABLED)
    assert tab.url_entry.get() == pl_url


def test_clear_queue_right_after_refresh_leaves_no_ghost_rows(tk_app, monkeypatch):
    urls = [f"https://www.youtube.com/watch?v=ghost{i:04d}" for i in range(1000)]
    queue_add_items(urls, status="draft")

    monkeypatch.setattr("gui.tabs.queue_tab.messagebox.askyesno", lambda *_a, **_kw: True)
    tk_app.queue_tab.refresh()
    # Immediately clear while batched tree drain still has pending rows
    assert len(tk_app.queue_tab._pending_tree_rows) > 0
    tk_app.queue_tab._clear_queue()

    end = time.monotonic() + 0.25
    while time.monotonic() < end:
        tk_app.root.update()
        time.sleep(0.01)

    assert queue_list_items(statuses=("draft", "queued"), limit=10000) == []
    assert len(tk_app.queue_tab.queue_tree.get_children()) == 0
    assert tk_app.queue_tab._pending_tree_rows == []
