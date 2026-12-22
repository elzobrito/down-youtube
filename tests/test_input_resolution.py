"""Toolkit-agnostic unit tests for app.input_resolution (no tkinter / no PySide6)."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from app.input_resolution import InputResolutionService, ResolvedItem


class _FakeYdl:
    def __init__(self, payload_or_fn):
        self._payload_or_fn = payload_or_fn

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def extract_info(self, url, download=False):
        assert download is False
        if callable(self._payload_or_fn):
            return self._payload_or_fn(url)
        return self._payload_or_fn


def test_service_does_not_import_tkinter_or_pyside6():
    repo_root = str(Path(__file__).resolve().parents[1])
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_root
    code = (
        "import sys; "
        "from app.input_resolution import InputResolutionService; "
        "svc = InputResolutionService(); "
        "h = svc.submit(['https://youtu.be/dQw4w9WgXcQ']); "
        "r = h.wait(timeout=5); "
        "assert r.status == 'done'; "
        "assert 'tkinter' not in sys.modules; "
        "assert 'PySide6' not in sys.modules; "
        "print('OK')"
    )
    out = subprocess.check_output([sys.executable, "-B", "-c", code], cwd=repo_root, env=env, text=True)
    assert out.strip() == "OK"


def test_resolve_single_playlist_context_external_local_and_batches(tmp_path):
    svc = InputResolutionService(default_timeout_seconds=10.0, default_batch_size=50)

    # 1. Single YouTube URL
    r_single = svc.submit(["https://youtu.be/abc12345"]).wait(timeout=5)
    assert r_single.status == "done"
    assert r_single.kind == "single_video"
    assert r_single.urls == ["https://www.youtube.com/watch?v=abc12345"]

    # 2. YouTube playlist with metadata preserved in order
    pl_payload = {
        "entries": [
            {
                "id": "vidA",
                "title": "Aula 1",
                "channel": "Canal X",
                "duration": 125,
                "thumbnail": "https://img.example/a.jpg",
            },
            {
                "id": "vidB",
                "title": "Aula 2",
                "uploader": "Canal X",
                "duration": 240,
                "thumbnails": [{"url": "https://img.example/b.jpg"}],
            },
        ]
    }
    r_pl = svc.submit(
        ["https://www.youtube.com/playlist?list=PL123"],
        ydl_factory=lambda _opts: _FakeYdl(pl_payload),
    ).wait(timeout=5)
    assert r_pl.status == "done"
    assert r_pl.kind == "playlist"
    assert r_pl.urls == [
        "https://www.youtube.com/watch?v=vidA",
        "https://www.youtube.com/watch?v=vidB",
    ]
    assert r_pl.items[0].title == "Aula 1"
    assert r_pl.items[0].channel == "Canal X"
    assert r_pl.items[0].duration == 125.0
    assert r_pl.items[0].thumbnail_url == "https://img.example/a.jpg"
    assert r_pl.items[0].playlist_index == 1
    assert r_pl.items[1].title == "Aula 2"
    assert r_pl.items[1].thumbnail_url == "https://img.example/b.jpg"
    assert r_pl.items[1].playlist_index == 2

    # 3. Watch URL with playlist context (default: single; expand_watch_list=True: full playlist)
    ctx_url = "https://www.youtube.com/watch?v=vidA&list=PL123"
    r_ctx_only = svc.submit([ctx_url], expand_watch_list=False).wait(timeout=5)
    assert r_ctx_only.status == "done"
    assert r_ctx_only.urls == ["https://www.youtube.com/watch?v=vidA"]

    r_ctx_all = svc.submit(
        [ctx_url],
        expand_watch_list=True,
        ydl_factory=lambda _opts: _FakeYdl(pl_payload),
    ).wait(timeout=5)
    assert r_ctx_all.status == "done"
    assert len(r_ctx_all.items) == 2

    # 4. External multi-site URL
    ext_payload = {
        "entries": [
            {"webpage_url": "https://vimeo.com/111", "title": "V1", "duration": 60},
            {"webpage_url": "https://vimeo.com/222", "title": "V2", "duration": 90},
        ]
    }
    r_ext = svc.submit(
        ["https://vimeo.com/channels/test"],
        ydl_factory=lambda _opts: _FakeYdl(ext_payload),
    ).wait(timeout=5)
    assert r_ext.status == "done"
    assert r_ext.kind == "external"
    assert r_ext.urls == ["https://vimeo.com/111", "https://vimeo.com/222"]
    assert [it.title for it in r_ext.items] == ["V1", "V2"]

    # 5. Local file
    local_file = tmp_path / "sample.mp4"
    local_file.write_bytes(b"fake")
    r_local = svc.submit([str(local_file)]).wait(timeout=5)
    assert r_local.status == "done"
    assert r_local.kind == "local"
    assert len(r_local.items) == 1
    assert r_local.items[0].input_type == "local"

    # 6. Imported list delivered in ordered batches
    batch_urls = [f"https://www.youtube.com/watch?v=id{i:04d}" for i in range(225)]
    seen_batches = []
    r_batch = svc.submit(
        batch_urls,
        batch_size=50,
        on_batch=lambda _rid, chunk: seen_batches.append([c.url for c in chunk]),
    ).wait(timeout=5)
    assert r_batch.status == "done"
    assert r_batch.kind == "batch"
    assert r_batch.batches_emitted == 5
    assert [len(b) for b in seen_batches] == [50, 50, 50, 50, 25]
    assert r_batch.urls == batch_urls


def test_resolution_cancellation_discards_stale_results():
    svc = InputResolutionService(default_timeout_seconds=10.0)
    entered = threading.Event()
    release = threading.Event()
    batches_received = []
    done_results = []

    def slow_extract(_url):
        entered.set()
        release.wait(timeout=5.0)
        return {"entries": [{"id": "stale1", "title": "Stale"}]}

    handle = svc.submit(
        ["https://www.youtube.com/playlist?list=PLSLOW"],
        on_batch=lambda _rid, chunk: batches_received.extend(chunk),
        on_done=done_results.append,
        ydl_factory=lambda _opts: _FakeYdl(slow_extract),
    )
    assert entered.wait(timeout=2.0)
    assert handle.cancel() is True
    release.set()
    time.sleep(0.05)

    snap = handle.snapshot()
    assert snap.status == "cancelled"
    assert snap.items == []
    assert batches_received == []
    assert len(done_results) == 1
    assert done_results[0].status == "cancelled"


def test_resolution_expiration_and_failure():
    svc = InputResolutionService(default_timeout_seconds=10.0)
    release = threading.Event()

    def blocked_extract(_url):
        release.wait(timeout=5.0)
        return {"entries": [{"id": "late1"}]}

    t0 = time.monotonic()
    h_exp = svc.submit(
        ["https://www.youtube.com/playlist?list=PLTIMEOUT"],
        timeout_seconds=0.12,
        ydl_factory=lambda _opts: _FakeYdl(blocked_extract),
    )
    res_exp = h_exp.wait(timeout=2.0)
    dt = time.monotonic() - t0
    release.set()
    assert res_exp.status == "expired"
    assert dt < 1.0
    assert res_exp.items == []

    # Unexpected failure in resolver
    def failing_resolve(*_a, **_kw):
        raise RuntimeError("boom-resolver")

    orig = svc._resolve_single
    svc._resolve_single = failing_resolve
    try:
        res_fail = svc.submit(["https://www.youtube.com/watch?v=x1"]).wait(timeout=2.0)
    finally:
        svc._resolve_single = orig
    assert res_fail.status == "failed"
    assert "boom-resolver" in (res_fail.error or "")


def test_per_entry_timeout_allows_slow_list_exceeding_total_timeout():
    svc = InputResolutionService(default_timeout_seconds=10.0)
    urls = [f"https://www.youtube.com/playlist?list=PLSLOW{i}" for i in range(4)]

    def slow_each(url):
        time.sleep(0.08)
        idx = url[-1]
        return {"entries": [{"id": f"v{idx}", "title": f"T{idx}"}]}

    # 4 * 0.08s = 0.32s > 0.20s total, but each entry is < 0.20s
    res = svc.submit(
        urls,
        timeout_seconds=0.20,
        fallback_on_error=True,
        ydl_factory=lambda _opts: _FakeYdl(slow_each),
    ).wait(timeout=3.0)

    assert res.status == "done"
    assert res.failed_count == 0
    assert res.urls == [
        "https://www.youtube.com/watch?v=v0",
        "https://www.youtube.com/watch?v=v1",
        "https://www.youtube.com/watch?v=v2",
        "https://www.youtube.com/watch?v=v3",
    ]


def test_unresponsive_link_expires_and_queue_mode_keeps_original_and_continues():
    svc = InputResolutionService(default_timeout_seconds=10.0)
    release = threading.Event()
    hung_pl = "https://www.youtube.com/playlist?list=PLHUNG"

    def hang_extract(_url):
        release.wait(timeout=5.0)
        return {"entries": [{"id": "never"}]}

    res = svc.submit(
        [
            "https://youtu.be/first1",
            hung_pl,
            "https://youtu.be/last2",
        ],
        timeout_seconds=0.12,
        fallback_on_error=True,
        ydl_factory=lambda _opts: _FakeYdl(hang_extract),
    ).wait(timeout=3.0)
    release.set()

    assert res.status == "done"
    assert res.failed_count == 1
    assert res.urls == [
        "https://www.youtube.com/watch?v=first1",
        hung_pl,
        "https://www.youtube.com/watch?v=last2",
    ]


def test_failing_playlist_in_middle_keeps_original_and_continues_in_order():
    svc = InputResolutionService(default_timeout_seconds=10.0)
    bad_pl = "https://www.youtube.com/playlist?list=PLBROKEN"

    def fail_extract(_url):
        raise RuntimeError("playlist unavailable")

    res = svc.submit(
        [
            "https://youtu.be/before1",
            bad_pl,
            "https://vimeo.com/99999",
            "https://youtu.be/after2",
        ],
        expand_external=False,
        fallback_on_error=True,
        ydl_factory=lambda _opts: _FakeYdl(fail_extract),
    ).wait(timeout=3.0)

    assert res.status == "done"
    assert res.failed_count == 1
    assert res.urls == [
        "https://www.youtube.com/watch?v=before1",
        bad_pl,
        "https://vimeo.com/99999",
        "https://www.youtube.com/watch?v=after2",
    ]


def test_whole_list_without_entries_is_not_replaced_by_the_video():
    svc = InputResolutionService(default_timeout_seconds=10.0)
    url = "https://www.youtube.com/watch?v=vidA&list=PL123"

    def broken(_url):
        raise RuntimeError("playlist unavailable")

    for answer in (broken, {"entries": []}):
        options = {"expand_watch_list": True, "ydl_factory": lambda _opts: _FakeYdl(answer)}
        assert svc.submit([url], **options).wait(timeout=5).items == []
        # Quem pede para manter o link em caso de falha recebe o original, com a falha contada.
        kept = svc.submit([url], fallback_on_error=True, **options).wait(timeout=5)
        assert (kept.urls, kept.failed_count) == ([url], 1)


FLAGGED = {"title": "Curso", "entries": [
    {"id": "video000001", "title": "Aula 1", "duration": 60},
    {"id": "video000002", "title": "[Private video]"},
    {"id": "video000001", "title": "Aula 1", "duration": 60},
    None,
    {"id": "video000003", "title": "Estreia", "live_status": "is_upcoming"},
    {"id": "video000004", "title": "Aula 2"},
]}
LIST = "https://www.youtube.com/playlist?list=PL1"


def test_details_mark_repeated_and_unavailable_videos_in_order():
    svc = InputResolutionService()
    result = svc.submit([LIST], details=True, ydl_factory=lambda _o: _FakeYdl(FLAGGED)).wait(5)
    assert [(i.video_id[-1], i.duplicate, i.unavailable, i.duration, i.playlist_index) for i in result.items] == [
        ("1", False, None, 60.0, 1), ("2", False, "privado", None, 2), ("1", True, None, 60.0, 3),
        ("3", False, "ainda não estreou", None, 4), ("4", False, None, None, 5)]
    assert {i.playlist_title for i in result.items} == {"Curso"}
    # Sem pedir detalhes, como a interface antiga, a CLI e a API: repetidos saem e nada é marcado.
    plain = svc.submit([LIST], ydl_factory=lambda _o: _FakeYdl(FLAGGED)).wait(5)
    assert [i.video_id[-1] for i in plain.items] == ["1", "2", "3", "4"]
    assert not any(i.duplicate or i.unavailable or i.playlist_title for i in plain.items)


def test_details_of_another_site_keep_repeated_entries_marked():
    page = {"entries": [{"url": f"https://exemplo.org/{n}", "title": n} for n in "aba"]}
    got = InputResolutionService().submit(
        ["https://exemplo.org/lista"], details=True, ydl_factory=lambda _o: _FakeYdl(page)).wait(5)
    assert [(i.title, i.duplicate) for i in got.items] == [("a", False), ("b", False), ("a", True)]


def test_single_video_is_looked_up_only_when_details_are_asked():
    asked = []

    def info(url):
        asked.append(url)
        return {"id": "abcdefghijk", "title": "Aula", "channel": "Canal", "duration": 90, "thumbnail": "https://i/x.jpg"}

    svc, options = InputResolutionService(), {"ydl_factory": lambda _o: _FakeYdl(info)}
    watch = "https://www.youtube.com/watch?v=abcdefghijk"
    assert svc.submit([f"{watch}&list=PL1"], **options).wait(5).items == [ResolvedItem(url=watch, source_site="youtube")]
    assert asked == []
    for url in (f"{watch}&list=PL1", "https://youtu.be/abcdefghijk"):
        item, = svc.submit([url], details=True, **options).wait(5).items
        assert (item.url, item.title, item.channel, item.duration, item.thumbnail_url) == (
            watch, "Aula", "Canal", 90.0, "https://i/x.jpg")
    assert asked == [watch, watch]  # o vídeo, nunca a lista


def test_unavailable_video_fails_without_showing_the_cookies_path(tmp_path):
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")

    def broken(_url):
        raise RuntimeError(f"Video unavailable ({cookies})")

    result = InputResolutionService().submit(["https://youtu.be/abcdefghijk"], details=True, cookies_path=str(cookies),
                                             ydl_factory=lambda _o: _FakeYdl(broken)).wait(5)
    assert result.status == "failed" and "Video unavailable" in result.error and str(cookies) not in result.error


def test_details_expire_and_a_cancelled_lookup_drops_the_late_answer():
    release = threading.Event()

    def slow(_url):
        release.wait(5)
        return {"id": "abcdefghijk", "title": "Tarde demais"}

    svc, options = InputResolutionService(), {"details": True, "ydl_factory": lambda _o: _FakeYdl(slow)}
    late = svc.submit(["https://youtu.be/abcdefghijk"], timeout_seconds=.2, **options).wait(5)
    assert late.status == "expired" and not late.items
    handle = svc.submit(["https://youtu.be/abcdefghijk"], **options)
    assert handle.cancel()
    release.set()
    time.sleep(.2)
    assert handle.snapshot().status == "cancelled" and not handle.snapshot().items and svc.active_count() == 0


def test_cancelling_the_lookup_ends_the_real_process(monkeypatch, tmp_path):
    """Só o endereço é falso: o yt-dlp de verdade espera um servidor que nunca responde."""
    import socket
    from core import download_process
    started = []
    real = download_process.subprocess.Popen

    def popen(*args, **kwargs):
        started.append(real(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(download_process.subprocess, "Popen", popen)
    monkeypatch.setattr(download_process, "register_child", lambda *_a, **_k: True)
    monkeypatch.setattr(download_process, "unregister_child", lambda *_a, **_k: None)
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(15)
        handle = InputResolutionService().submit([f"http://127.0.0.1:{server.getsockname()[1]}/a"], details=True)
        client, _ = server.accept()
        with client:
            handle.cancel()
            assert started[0].wait(5) is not None


def test_thousand_entries_are_marked_quickly():
    many = {"title": "Mil", "entries": [{"id": f"v{i % 990:010}", "title": f"Aula {i}"} for i in range(1000)]}
    began = time.monotonic()
    got = InputResolutionService().submit([LIST], details=True, ydl_factory=lambda _o: _FakeYdl(many)).wait(10)
    assert len(got.items) == 1000 and sum(i.duplicate for i in got.items) == 10
    assert time.monotonic() - began < 2
