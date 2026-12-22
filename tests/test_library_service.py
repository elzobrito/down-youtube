"""Tests for app/library.py (V-01, V-02, V-03, M-03, API/CLI compat, 10k pagination)."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from config import Config, DATA_DIR_ENV_VAR
from database import add_video, init_database, save_transcription


@pytest.fixture
def iso_lib(tmp_path, monkeypatch):
    iso = tmp_path / "iso_lib"
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)
    Config._instance = None
    init_database()
    yield tmp_path, iso
    Config._instance = None


def test_defect_v03_library_search_returns_title_not_video_id_in_service_api_and_cli(iso_lib, capsys):
    """V-03: app/library.list_transcriptions(query=...), GET /v1/library?q=..., and
    CLI `library list -q ...` must return the real video title (never video_id) with all keys."""
    from fastapi.testclient import TestClient

    from api.main import create_app
    from app.library import list_transcriptions
    from cli.main import main as cli_main

    vid = add_video(
        "https://www.youtube.com/watch?v=v03test",
        video_id="v03test",
        title="Titulo Real do Video V03",
        channel="Canal V03",
    )
    tid = save_transcription(
        vid,
        "Este texto contem a palavra rarissima abracadabra para busca.",
        language="portuguese",
        model="small",
    )

    # 1. Service
    items = list_transcriptions(query="abracadabra", limit=10)
    assert len(items) == 1
    item = items[0]
    assert item["id"] == tid
    assert item["title"] == "Titulo Real do Video V03", f"V-03: got title={item['title']!r}"
    assert item["channel"] == "Canal V03"
    assert item["language"] == "portuguese"
    for required_key in ("id", "title", "channel", "language", "word_count", "duration", "created_at", "is_used"):
        assert required_key in item

    # 2. API
    client = TestClient(create_app())
    resp = client.get("/v1/library", params={"q": "abracadabra", "limit": 10, "offset": 0})
    assert resp.status_code == 200
    api_items = resp.json()["items"]
    assert len(api_items) == 1
    assert api_items[0]["title"] == "Titulo Real do Video V03"
    for required_key in ("id", "title", "channel", "language", "word_count", "duration", "created_at", "is_used"):
        assert required_key in api_items[0]

    # 3. CLI
    rc = cli_main(["library", "list", "-q", "abracadabra", "--limit", "10"])
    assert rc == 0
    cli_items = json.loads(capsys.readouterr().out)
    assert len(cli_items) == 1
    assert cli_items[0]["title"] == "Titulo Real do Video V03"


def test_defect_v01_library_pagination_10000_transcriptions_total_no_gaps_and_timing(iso_lib):
    """V-01: SQL pagination over 10,000 transcriptions returns exact total, disjoint
    ordered pages with no holes or duplicates, and fast page latency."""
    from app import library as lib_mod

    assert hasattr(lib_mod, "query_transcriptions"), "V-01: app.library.query_transcriptions missing"

    db_path = Path(Config().db_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("BEGIN")
    conn.executemany(
        "INSERT INTO videos (id, url, title, channel) VALUES (?, ?, ?, ?)",
        [(i, f"https://example.com/v/{i}", f"Video {i:05d}", "Chan") for i in range(1, 10001)],
    )
    conn.executemany(
        "INSERT INTO transcriptions (id, video_id, language, full_text, word_count, created_at) "
        "VALUES (?, ?, 'portuguese', ?, 3, ?)",
        [
            (i, i, f"texto numero {i}", f"2026-01-01 00:{(i // 60) % 60:02d}:{i % 60:02d}")
            for i in range(1, 10001)
        ],
    )
    conn.commit()
    conn.close()

    t0 = time.perf_counter()
    p0 = lib_mod.query_transcriptions(limit=50, offset=0)
    page0_ms = (time.perf_counter() - t0) * 1000.0
    p1 = lib_mod.query_transcriptions(limit=50, offset=50)
    p_mid = lib_mod.query_transcriptions(limit=50, offset=5000)
    p_last = lib_mod.query_transcriptions(limit=50, offset=9950)

    assert p0["total"] == 10000
    assert len(p0["items"]) == 50
    assert len(p1["items"]) == 50
    assert len(p_mid["items"]) == 50
    assert len(p_last["items"]) == 50
    # Disjoint pages
    ids0 = [x["id"] for x in p0["items"]]
    ids1 = [x["id"] for x in p1["items"]]
    assert set(ids0).isdisjoint(set(ids1))
    # Full walk of 1000 rows in 20 pages -> exact 1000 distinct items, no holes/duplicates
    seen = []
    for off in range(0, 1000, 50):
        pg = lib_mod.query_transcriptions(limit=50, offset=off)
        seen.extend(x["id"] for x in pg["items"])
    assert len(seen) == 1000
    assert len(set(seen)) == 1000
    assert page0_ms < 2000.0, f"10k page took {page0_ms:.1f}ms"


def test_defect_v02_language_filter_pt_matches_portuguese_without_rewriting_db(iso_lib):
    """V-02: Filtering by 'pt' finds rows stored as 'portuguese' without rewriting DB values."""
    from app import library as lib_mod

    assert hasattr(lib_mod, "query_transcriptions"), "V-02: query_transcriptions missing"

    v1 = add_video("https://example.com/pt1", title="PT 1")
    v2 = add_video("https://example.com/en1", title="EN 1")
    t_pt = save_transcription(v1, "ola mundo", language="portuguese", model="small")
    save_transcription(v2, "hello world", language="english", model="small")

    res_pt = lib_mod.query_transcriptions(language="pt", limit=50)
    assert res_pt["total"] == 1
    assert res_pt["items"][0]["id"] == t_pt
    assert res_pt["items"][0]["language"] == "portuguese"
    assert res_pt["items"][0]["language_code"] == "pt"

    # DB row was NOT rewritten
    conn = sqlite3.connect(str(Config().db_path))
    raw_lang = conn.execute("SELECT language FROM transcriptions WHERE id = ?", (t_pt,)).fetchone()[0]
    conn.close()
    assert raw_lang == "portuguese"


def test_defect_m03_search_covers_title_filename_and_content_without_duplicates(iso_lib):
    """M-03: Search covers title, filename, and content with a single row per transcription."""
    from app import library as lib_mod

    v_title = add_video("https://example.com/t1", title="Palestra Quântica Especial")
    t_title = save_transcription(v_title, "conteudo generico sem termo", language="pt", model="small")

    v_file = add_video("/media/aula_gravacao_alfa.mp4", title="Sem nome", audio_path="/media/aula_gravacao_alfa.wav")
    t_file = save_transcription(v_file, "outro conteudo qualquer", language="pt", model="small")

    v_all = add_video("/media/zumbi_unico.mp4", title="zumbi_unico titulo")
    t_all = save_transcription(v_all, "texto tambem contem zumbi_unico", language="pt", model="small")

    # Behavioral check that runs on both before and after
    by_file = lib_mod.list_transcriptions(query="aula_gravacao_alfa")
    assert [x["id"] for x in by_file] == [t_file], f"M-03: filename search failed: {by_file!r}"

    r1 = lib_mod.query_transcriptions(query="Quântica")
    assert [x["id"] for x in r1["items"]] == [t_title]

    r2 = lib_mod.query_transcriptions(query="aula_gravacao_alfa")
    assert [x["id"] for x in r2["items"]] == [t_file]

    # Matches title, filename AND content -> still ONE single row
    r3 = lib_mod.query_transcriptions(query="zumbi_unico")
    assert r3["total"] == 1
    assert [x["id"] for x in r3["items"]] == [t_all]


def test_control_app_services_import_no_tk_or_qt():
    """Contract §1: app/ layer services must never import tkinter or PySide6."""
    import ast

    forbidden = ("tkinter", "PySide6", "PyQt5", "PyQt6")
    for rel in ("app/library.py", "app/history.py", "app/files.py", "app/settings.py"):
        tree = ast.parse(Path(rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not any(alias.name == f or alias.name.startswith(f + ".") for f in forbidden), (rel, alias.name)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not any(mod == f or mod.startswith(f + ".") for f in forbidden), (rel, mod)


def test_defect_r2_m03_search_ignores_url_directories_and_extension_only(iso_lib):
    """EV-898 #3(a,b): M-03 search must NOT match URL, directory names ('downloads', 'youtube',
    'Users'), or file extension alone ('m4a', '.m4a'), while matching full filename with extension."""
    from app.library import query_transcriptions

    v_yt = add_video(
        "https://www.youtube.com/watch?v=xyz123",
        title="Palestra Biologia",
        channel="Canal Ciencia",
        audio_path="/home/user/downloads/youtube/palestra_quanta.m4a",
    )
    t_yt = save_transcription(v_yt, "conteudo sobre celulas e enzimas", language="pt", model="small")

    v_win = add_video(
        "https://example.com/local",
        title="Entrevista Local",
        channel="Canal Local",
        video_path=r"C:\Users\Downloads\gravacao_win.mp3",
    )
    t_win = save_transcription(v_win, "conversa sobre economia", language="en", model="small")

    # Directory names and URL host MUST NOT match
    assert query_transcriptions(query="downloads")["total"] == 0
    assert query_transcriptions(query="youtube")["total"] == 0
    assert query_transcriptions(query="Users")["total"] == 0
    # Extension alone MUST NOT match
    assert query_transcriptions(query="m4a")["total"] == 0
    assert query_transcriptions(query=".m4a")["total"] == 0
    assert query_transcriptions(query="mp3")["total"] == 0

    # Full filename with extension MUST match
    r_full1 = query_transcriptions(query="palestra_quanta.m4a")
    assert r_full1["total"] == 1 and [x["id"] for x in r_full1["items"]] == [t_yt]
    r_full2 = query_transcriptions(query="gravacao_win.mp3")
    assert r_full2["total"] == 1 and [x["id"] for x in r_full2["items"]] == [t_win]


def test_defect_r2_m03_search_escapes_percent_underscore_and_backslash_literals(iso_lib):
    """EV-898 #3(c): %, _ and \\ must be matched literally, never as SQL LIKE wildcards."""
    from app.library import query_transcriptions

    v_plain = add_video("https://example.com/p1", title="Video Normal", channel="Canal Normal")
    save_transcription(v_plain, "texto simples sem simbolos especiais", language="pt", model="small")

    v_pct = add_video("https://example.com/p2", title="Taxa 100% Real", channel="Canal Fin")
    t_pct = save_transcription(v_pct, "crescimento de 100% no ano", language="pt", model="small")

    v_und = add_video("https://example.com/p3", title="Curso foo_bar", channel="Canal Dev")
    t_und = save_transcription(v_und, "variavel foo_bar explicada", language="pt", model="small")

    v_bs = add_video("https://example.com/p4", title="Caminho a\\b", channel="Canal Sys")
    t_bs = save_transcription(v_bs, "sequencia literal a\\b no texto", language="pt", model="small")

    r_pct = query_transcriptions(query="%")
    assert r_pct["total"] == 1 and [x["id"] for x in r_pct["items"]] == [t_pct]

    r_und = query_transcriptions(query="_")
    assert r_und["total"] == 1 and [x["id"] for x in r_und["items"]] == [t_und]

    r_bs = query_transcriptions(query="a\\b")
    assert r_bs["total"] == 1 and [x["id"] for x in r_bs["items"]] == [t_bs]


def test_control_r2_m03_search_by_filename_finds_single_row_with_language_filter(iso_lib):
    """Control for EV-898 #3: filename search returns single row with coherent total and language filter."""
    from app.library import query_transcriptions

    v1 = add_video(
        "https://example.com/f1",
        title="Episodio Especial",
        audio_path="/tmp/sub/episodio_unico_42.wav",
        video_path="/tmp/sub/episodio_unico_42.mp4",
    )
    t1 = save_transcription(v1, "texto em portugues", language="portuguese", model="small")

    v2 = add_video(
        "https://example.com/f2",
        title="English Episode",
        audio_path="/tmp/sub/episodio_unico_42_en.wav",
    )
    save_transcription(v2, "english content", language="english", model="small")

    res_all = query_transcriptions(query="episodio_unico_42")
    assert res_all["total"] == 2
    res_pt = query_transcriptions(query="episodio_unico_42", language="pt")
    assert res_pt["total"] == 1 and [x["id"] for x in res_pt["items"]] == [t1]


def test_control_set_used_is_explicit_and_refuses_unavailable(iso_lib):
    from app import library

    vid = add_video("https://example.com/used", title="Usada")
    group = library.create_comparison_group(vid, active_text="ativa", alternative_text="outra")
    tid = group["active_id"]
    # Repetir o mesmo pedido não pode inverter o valor.
    for value in (True, True, False, False):
        assert library.set_transcription_used(tid, value) is value
        assert library.query_transcriptions()["items"][0]["is_used"] is value
    for missing in (group["alternative_id"], 9999):
        with pytest.raises(ValueError):
            library.set_transcription_used(missing, True)
    assert not library.get_transcription_detail(group["alternative_id"])["is_used"]


def test_control_view_selection_matches_tk_rule(iso_lib):
    from app import library
    from database import approve_transcription_revision, create_transcription_revision
    from gui.tabs.library_tab import select_transcription_view as tk_rule

    vid = add_video("https://example.com/view", title="Versões")
    tid = save_transcription(vid, "texto original", segments=[{"start": 0, "end": 1, "text": "x"}])
    original = library.get_transcription_detail(tid)
    revision = create_transcription_revision(
        tid, model="m", prompt_version="1", glossary_version="1",
        improved_text="texto aprimorado", study_markdown="# Estudo")
    approve_transcription_revision(revision["id"])
    revised = library.get_transcription_detail(tid)
    for detail in (original, revised):
        for mode in ("Original", "Aprimorada", "Estudo", "", None, "Outra"):
            assert library.select_transcription_view(detail, mode) == tk_rule(detail, mode)
    assert library.select_transcription_view(original, "Estudo")[2] == "Original"
    assert library.select_transcription_view(revised, "Aprimorada")[0] == "texto aprimorado"
    assert library.select_transcription_view(revised, "Estudo")[0] == "# Estudo"


def test_control_delete_is_refused_while_any_version_is_improving(iso_lib):
    from app import library

    vid = add_video("https://example.com/busy", title="Ocupada")
    group = library.create_comparison_group(vid, active_text="ativa", alternative_text="outra")
    a, b = group["active_id"], group["alternative_id"]
    with library.improving(b):
        assert library.is_improving(b) and not library.is_improving(a)
        with pytest.raises(library.TranscriptionBusyError):
            library.delete_version(a, mode="delete_all", confirmed_ids=[a, b])
        assert library.get_transcription_detail(a) and library.get_transcription_detail(b)
    assert not library.is_improving(b)
    assert sorted(library.delete_version(a, mode="delete_all", confirmed_ids=[a, b])["deleted_ids"]) == [a, b]
