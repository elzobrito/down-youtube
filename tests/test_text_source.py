"""Tests for text origin, active version, V-09 deletion, RAG transactional sync,
schema 5->6 migration, and simulated Qt -> Tkinter -> Qt flow (contract §8)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from config import Config, DATA_DIR_ENV_VAR
from database import (
    add_video,
    approve_transcription_revision,
    create_transcription_revision,
    deactivate_transcription_revision,
    delete_transcription,
    get_all_transcriptions,
    get_latest_transcription_for_source,
    get_transcription,
    get_transcription_by_audio_hash,
    get_transcription_stats,
    get_used_transcriptions_count,
    init_database,
    save_transcription,
    search_transcriptions,
    set_setting,
)


@pytest.fixture
def iso_src(tmp_path, monkeypatch):
    iso = tmp_path / "iso_src"
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)
    Config._instance = None
    init_database()
    yield tmp_path, iso
    Config._instance = None


def test_defect_v09_delete_transcription_removes_chats_messages_translations_and_revisions_atomically(iso_src):
    """V-09: delete_transcription must explicitly remove chat_sessions, chat_messages,
    translations, and transcription_revisions in the same transaction and return counts."""
    vid = add_video("https://example.com/v09", title="Video V09")
    tid = save_transcription(vid, "texto original v09", language="pt", model="small")

    create_transcription_revision(
        tid,
        model="gpt",
        prompt_version="v1",
        glossary_version="g1",
        improved_text="texto revisado v09",
    )
    conn = sqlite3.connect(str(Config().db_path))
    cur = conn.cursor()
    cur.execute("INSERT INTO chat_sessions (transcription_id, title) VALUES (?, 'Chat 1')", (tid,))
    sid = cur.lastrowid
    cur.execute("INSERT INTO chat_messages (session_id, role, content) VALUES (?, 'user', 'oi')", (sid,))
    cur.execute("INSERT INTO chat_messages (session_id, role, content) VALUES (?, 'assistant', 'ola')", (sid,))
    cur.execute(
        "INSERT INTO translations (transcription_id, target_language, translated_text) VALUES (?, 'en', 'hi')",
        (tid,),
    )
    conn.commit()
    conn.close()

    res = delete_transcription(tid)

    conn = sqlite3.connect(str(Config().db_path))
    assert conn.execute("SELECT COUNT(*) FROM transcriptions WHERE id = ?", (tid,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM transcription_revisions WHERE transcription_id = ?", (tid,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM chat_sessions WHERE transcription_id = ?", (tid,)).fetchone()[0] == 0, "V-09: orphan chat_sessions left!"
    assert conn.execute("SELECT COUNT(*) FROM chat_messages WHERE session_id = ?", (sid,)).fetchone()[0] == 0, "V-09: orphan chat_messages left!"
    assert conn.execute("SELECT COUNT(*) FROM translations WHERE transcription_id = ?", (tid,)).fetchone()[0] == 0, "V-09: orphan translations left!"
    conn.close()

    assert isinstance(res, dict)
    assert res["revisions"] == 1
    assert res["chat_sessions"] == 1
    assert res["chat_messages"] == 2
    assert res["translations"] == 1


def test_defect_rag_active_only_forget_when_disabled_and_remember_filtering(iso_src, monkeypatch):
    """Contract §8 Memória:
    - app_text_transcription_ids only includes is_effective=1.
    - enqueue_forget / delete_transcription records 'forget' even when rag_enabled='0'.
    - remember() discards deleted, inactive, and pending-job transcriptions AND rebuilds
      context ONLY from accepted hits (never leaking raw CLI context)."""
    from core import rag_bridge

    # 1. With RAG disabled, enqueue_forget MUST still persist into rag_index_jobs
    set_setting("rag_enabled", "0")
    vid = add_video("https://example.com/rag1", title="Video RAG")
    tid_del = save_transcription(vid, "texto para apagar", language="pt", model="small")
    rag_bridge.enqueue_forget(tid_del)

    conn = sqlite3.connect(str(Config().db_path))
    forget_count = conn.execute(
        "SELECT COUNT(*) FROM rag_index_jobs WHERE transcription_id = ? AND op = 'forget'",
        (tid_del,),
    ).fetchone()[0]
    conn.close()
    assert forget_count >= 1, "enqueue_forget did not record job when rag_enabled='0'!"

    # 2. Create active + inactive versions (if schema v6 exists) and verify app_text_transcription_ids
    set_setting("rag_enabled", "1")
    from app.library import create_comparison_group, get_memory_status

    cmp = create_comparison_group(
        vid,
        active_text="versao ativa whisper",
        alternative_text="versao inativa legenda",
    )
    active_id = cmp["active_id"]
    inactive_id = cmp["alternative_id"]
    ids_for_rag = rag_bridge.app_text_transcription_ids()
    assert active_id in ids_for_rag
    assert inactive_id not in ids_for_rag, "app_text_transcription_ids included inactive version!"

    # Create a clean ready transcription (mark its rag_index_jobs done)
    vid2 = add_video("https://example.com/rag2", title="Video Pronto")
    ready_id = save_transcription(vid2, "texto pronto e valido", language="pt", model="small")
    conn = sqlite3.connect(str(Config().db_path))
    conn.execute("UPDATE rag_index_jobs SET status = 'done' WHERE transcription_id = ?", (ready_id,))
    # Keep active_id with a queued job (pending)
    conn.execute("DELETE FROM rag_index_jobs WHERE transcription_id = ?", (active_id,))
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts) VALUES (?, 'index', 'queued', 0)",
        (active_id,),
    )
    conn.commit()
    conn.close()

    # Delete tid_del
    delete_transcription(tid_del)

    # Check memory_status reports "Memória em atualização" + active fallback text
    st_pending = get_memory_status(active_id)
    assert st_pending["updating"] is True
    assert st_pending["label"] == "Memória em atualização"
    assert "versao ativa whisper" in st_pending["fallback_full_text"]

    # 3. remember() receives hits for deleted, inactive, pending, AND ready; raw CLI context has leaked text
    monkeypatch.setattr(rag_bridge, "ensure_memory_base", lambda **k: {"ok": True})
    monkeypatch.setattr(rag_bridge, "process_queue", lambda **k: {"ok": True, "processed": 0})
    monkeypatch.setattr(
        rag_bridge,
        "run_cli",
        lambda args, **k: {
            "ok": True,
            "context": "RAW CLI CONTEXT WITH LEAKED DELETED/INACTIVE/PENDING TEXT",
            "hits": [
                {"filename": f"t-{tid_del}.md", "chunk_text": "LEAK_DELETED", "score": 0.99},
                {"filename": f"t-{inactive_id}.md", "chunk_text": "LEAK_INACTIVE", "score": 0.95},
                {"filename": f"t-{active_id}.md", "chunk_text": "LEAK_PENDING", "score": 0.90},
                {"filename": f"t-{ready_id}.md", "chunk_text": "ACCEPTED_READY_CONTENT", "score": 0.85},
            ],
        },
    )

    mem = rag_bridge.remember("qualquer pergunta")
    assert mem["ok"] is True
    assert [h["transcription_id"] for h in mem["hits"]] == [ready_id]
    assert mem["hit_count"] == 1
    assert "ACCEPTED_READY_CONTENT" in mem["context"]
    assert "LEAK_DELETED" not in mem["context"]
    assert "LEAK_INACTIVE" not in mem["context"]
    assert "LEAK_PENDING" not in mem["context"]
    assert "RAW CLI CONTEXT" not in mem["context"]


def test_control_partial_unique_index_and_delete_trigger_enforced_by_raw_sql(iso_src):
    """Contract §8: Partial unique index prevents two active rows in a comparison_group;
    BEFORE DELETE trigger prevents deleting active row while an alternative exists."""
    from app.library import create_comparison_group

    vid = add_video("https://example.com/sqlguard", title="SQL Guard")
    cmp = create_comparison_group(
        vid, active_text="ativa", alternative_text="alternativa", comparison_group="grp-sql"
    )

    conn = sqlite3.connect(str(Config().db_path))
    # 1. Partial unique index refuses second is_effective=1 in same comparison_group
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO transcriptions (video_id, full_text, comparison_group, is_effective) "
            "VALUES (?, 'duas ativas', 'grp-sql', 1)",
            (vid,),
        )
    # 2. Trigger refuses raw SQL DELETE of active row while alternative exists
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM transcriptions WHERE id = ?", (cmp["active_id"],))
    conn.close()


def test_control_switch_failure_isolation_delete_modes_and_duplicity_rules(iso_src, monkeypatch):
    """Contract §8:
    - Switch updates both rows + rag_index_jobs in ONE transaction; RAG failure after commit
      does NOT roll back the switch.
    - Delete modes: inactive single, active without choice -> ActiveVersionDeletionError,
      active with swap, delete_all requiring exact confirmed_ids.
    - Duplicity: link/video sees all origins; audio_hash sees ONLY 'whisper'."""
    from app.library import (
        create_comparison_group,
        delete_version,
        list_video_versions,
        switch_active_version,
    )
    from core import rag_bridge
    from database import ActiveVersionDeletionError

    vid = add_video(
        "https://www.youtube.com/watch?v=dup_vid",
        video_id="dup_vid",
        title="Dup Rule",
        source_site="youtube",
    )
    # Caption origin with audio_hash='h-cap' must NOT trigger audio_hash duplicity
    cap_id = save_transcription(
        vid, "legenda", language="pt", model="caption", audio_hash="h-cap", source_kind="caption_author"
    )
    assert get_latest_transcription_for_source(url="https://www.youtube.com/watch?v=dup_vid") is not None
    assert get_latest_transcription_for_source(video_id="dup_vid", source_site="youtube") is not None
    assert get_transcription_by_audio_hash("h-cap") is None

    # Whisper origin with audio_hash='h-wh' DOES trigger audio_hash duplicity
    wh_id = save_transcription(
        vid, "whisper", language="pt", model="small", audio_hash="h-wh", source_kind="whisper"
    )
    assert get_transcription_by_audio_hash("h-wh")[0] == wh_id

    # Comparison group + switch with failing RAG background scheduler
    vid2 = add_video("https://example.com/sw", title="Switch Video")
    cmp = create_comparison_group(vid2, active_text="v1 whisper", alternative_text="v2 legenda")
    a_id, b_id = cmp["active_id"], cmp["alternative_id"]

    # Force RAG processing to raise -> switch MUST remain committed & jobs queued!
    monkeypatch.setattr(rag_bridge, "schedule_background", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("rag down")))
    sw = switch_active_version(b_id)
    assert sw["changed"] is True
    assert sw["previous_id"] == a_id
    assert sw["active_id"] == b_id
    assert get_transcription(b_id)["is_effective"] == 1
    assert get_transcription(a_id)["is_effective"] == 0

    conn = sqlite3.connect(str(Config().db_path))
    ops = {
        (r[0], r[1])
        for r in conn.execute(
            "SELECT transcription_id, op FROM rag_index_jobs WHERE transcription_id IN (?, ?) AND status = 'queued'",
            (a_id, b_id),
        ).fetchall()
    }
    conn.close()
    assert (a_id, "forget") in ops
    assert (b_id, "index") in ops

    # Direct accessors see ONLY b_id (active), never a_id
    assert a_id not in [r[0] for r in get_all_transcriptions()]
    assert b_id in [r[0] for r in get_all_transcriptions()]
    assert not search_transcriptions("v1 whisper")
    assert search_transcriptions("v2 legenda")

    # Deleting active b_id without choice raises ActiveVersionDeletionError
    with pytest.raises(ActiveVersionDeletionError):
        delete_version(b_id, mode="single")

    # Deleting inactive a_id succeeds without affecting b_id
    res_inact = delete_version(a_id, mode="single")
    assert res_inact["deleted"] is True
    assert get_transcription(b_id)["is_effective"] == 1

    # delete_all requires exact confirmed_ids
    vid3 = add_video("https://example.com/delall", title="Del All")
    cmp3 = create_comparison_group(vid3, active_text="t1", alternative_text="t2")
    with pytest.raises(ValueError):
        delete_version(cmp3["active_id"], mode="delete_all", confirmed_ids=[cmp3["active_id"]])
    res_all = delete_version(
        cmp3["active_id"],
        mode="delete_all",
        confirmed_ids=[cmp3["active_id"], cmp3["alternative_id"]],
    )
    assert sorted(res_all["deleted_ids"]) == sorted([cmp3["active_id"], cmp3["alternative_id"]])
    assert list_video_versions(comparison_group=cmp3["comparison_group"]) == []


def test_control_qt_to_tkinter_to_qt_comparison_delete_flow(iso_src, monkeypatch):
    """Contract §8 required test (Qt -> Tkinter -> Qt):
    Create comparison via service; in real Tk LibraryTab (Xvfb), see ONLY the active version
    and delete it with swap; via service, verify the other version is now active, memory queue
    has forget+index, and no group is left without an active version."""
    import tkinter as tk
    from tkinter import ttk
    from app.library import create_comparison_group, list_video_versions
    from gui.tabs.library_tab import LibraryTab

    vid = add_video("https://example.com/qttktqt", title="Video Qt Tk Qt")
    cmp = create_comparison_group(
        vid,
        active_text="texto ativo whisper",
        alternative_text="texto alternativo legenda",
    )
    a_id, b_id = cmp["active_id"], cmp["alternative_id"]

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    try:
        nb = ttk.Notebook(root)
        nb.pack()
        dummy_app = type("DummyApp", (), {"root": root, "style": ttk.Style(root)})()
        tab = LibraryTab(nb, app=dummy_app)
        nb.add(tab, text="Biblioteca")
        root.update()

        # Tkinter sees ONLY the active version (a_id), NOT the inactive b_id
        tree_ids = [int(iid) for iid in tab.tree.get_children()]
        assert a_id in tree_ids
        assert b_id not in tree_ids

        # Select active version and delete via Tkinter confirming swap
        tab.tree.selection_set(str(a_id))
        monkeypatch.setattr("gui.tabs.library_tab.messagebox.askyesno", lambda *a, **k: True)
        tab._delete_selected()
        root.update()

        # Now Tkinter shows b_id as active and a_id is gone
        tree_ids_after = [int(iid) for iid in tab.tree.get_children()]
        assert b_id in tree_ids_after
        assert a_id not in tree_ids_after
    finally:
        root.destroy()

    # Back in service ("Qt"): b_id is active, a_id is deleted, RAG has forget(a_id) + index(b_id)
    assert get_transcription(a_id) is None
    b_row = get_transcription(b_id)
    assert b_row is not None and b_row["is_effective"] == 1
    versions = list_video_versions(comparison_group=cmp["comparison_group"])
    assert len(versions) == 1 and versions[0]["id"] == b_id and versions[0]["is_effective"] == 1

    conn = sqlite3.connect(str(Config().db_path))
    ops = {
        (r[0], r[1])
        for r in conn.execute(
            "SELECT transcription_id, op FROM rag_index_jobs WHERE transcription_id IN (?, ?)",
            (a_id, b_id),
        ).fetchall()
    }
    conn.close()
    assert (a_id, "forget") in ops
    assert (b_id, "index") in ops


def test_control_schema_v5_to_v6_migration_and_future_version_guard(iso_src):
    """Schema 5 -> 6 migrates once with backup, existing transcriptions stay active,
    and a future user_version > 6 is never downgraded."""
    import database

    _tmp, iso = iso_src
    db_path = Path(Config().db_path)

    # Seed a transcription & history row, then simulate v5 schema without v6 columns
    vid = add_video("https://example.com/v5", title="V5 Row")
    tid = save_transcription(vid, "texto v5", language="portuguese", model="small")

    conn = sqlite3.connect(str(db_path))
    conn.execute("DROP TRIGGER IF EXISTS trg_transcriptions_prevent_delete_active_with_alt")
    conn.execute("DROP INDEX IF EXISTS idx_transcriptions_effective_group")
    conn.execute("DROP INDEX IF EXISTS idx_transcriptions_comparison_group")
    conn.execute("DROP INDEX IF EXISTS idx_transcriptions_effective_created")
    conn.execute(
        """
        CREATE TABLE transcriptions_v5 AS
        SELECT id, video_id, language, full_text, segments_json, word_count,
               duration_seconds, model_used, audio_hash, created_at, updated_at,
               is_used, source_audio_hash, asr_preprocess_requested,
               asr_preprocess_applied, asr_preprocess_filter, asr_preprocess_fallback_reason
        FROM transcriptions
        """
    )
    conn.execute("DROP TABLE transcriptions")
    conn.execute("ALTER TABLE transcriptions_v5 RENAME TO transcriptions")
    conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES ('min_writer_schema', '5')")
    conn.execute("PRAGMA user_version = 5")
    conn.commit()
    conn.close()

    database._db_initialized_path = None
    ver = init_database()
    assert ver == 6

    row = get_transcription(tid)
    assert row is not None
    assert row["is_effective"] == 1
    assert row["source_kind"] == "whisper"
    assert len(list((iso / "backups").glob("pre-migration-v5-to-v6-*.db"))) == 1

    # Future version > 6 is NEVER downgraded
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA user_version = 99")
    conn.commit()
    conn.close()
    database._db_initialized_path = None
    assert init_database() == 99


def test_control_rag_job_enqueued_atomically_rolls_back_on_mid_tx_failure(iso_src, monkeypatch):
    """Contract §8.4: switch and delete enqueue rag_index_jobs in the SAME transaction;
    a mid-transaction failure rolls back BOTH the transcription change and rag_index_jobs."""
    import database
    from app.library import create_comparison_group

    vid = add_video("https://example.com/atomic_rag", title="Atomic RAG")
    cmp = create_comparison_group(
        vid,
        active_text="texto ativo",
        alternative_text="texto alternativo",
    )
    a_id, b_id = cmp["active_id"], cmp["alternative_id"]

    # Clear any prior jobs so we can assert exact rollback
    conn = sqlite3.connect(str(Config().db_path))
    conn.execute("DELETE FROM rag_index_jobs")
    conn.commit()
    conn.close()

    real_enqueue = database._enqueue_rag_job_on_cursor
    calls = {"n": 0}

    def _boom_on_second(cursor, transcription_id, op):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("mid-tx rag enqueue failure")
        return real_enqueue(cursor, transcription_id, op)

    monkeypatch.setattr(database, "_enqueue_rag_job_on_cursor", _boom_on_second)
    with pytest.raises(RuntimeError, match="mid-tx rag enqueue failure"):
        database.switch_effective_transcription(b_id)

    # Both transcriptions and rag_index_jobs must remain completely untouched
    assert get_transcription(a_id)["is_effective"] == 1
    assert get_transcription(b_id)["is_effective"] == 0
    conn = sqlite3.connect(str(Config().db_path))
    count = conn.execute("SELECT COUNT(*) FROM rag_index_jobs").fetchone()[0]
    conn.close()
    assert count == 0


def test_defect_r2_exhausted_rag_error_with_posterior_done_restores_remember_and_ready(iso_src, monkeypatch):
    """EV-898 #2(a,b,e): An exhausted error (attempts >= max) followed by a posterior 'done' job
    (done.id > err.id, even with identical timestamp) must NOT block remember or stay 'updating'."""
    from core import rag_bridge
    from database import get_pending_rag_transcription_ids, has_pending_rag_job

    vid = add_video("https://example.com/exh_done", title="Exhausted Then Done")
    tid = save_transcription(vid, "texto recuperado apos erro", language="pt", model="small")

    conn = sqlite3.connect(str(Config().db_path))
    conn.execute("DELETE FROM rag_index_jobs WHERE transcription_id = ?", (tid,))
    same_ts = "2026-12-18 10:00:00"
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts, last_error, created_at, updated_at) "
        "VALUES (?, 'index', 'error', 3, 'boom', ?, ?)",
        (tid, same_ts, same_ts),
    )
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts, last_result, created_at, updated_at) "
        "VALUES (?, 'index', 'done', 1, 'indexed', ?, ?)",
        (tid, same_ts, same_ts),
    )
    conn.commit()
    conn.close()

    assert has_pending_rag_job(tid) is False
    assert tid not in get_pending_rag_transcription_ids()

    st = rag_bridge.memory_status_for_transcription(tid)
    assert st["status"] == "ready"
    assert st["label"] == "Atualizada"
    assert st["updating"] is False

    monkeypatch.setattr(rag_bridge, "ensure_memory_base", lambda **k: {"ok": True})
    monkeypatch.setattr(rag_bridge, "process_queue", lambda **k: {"ok": True, "processed": 0})
    monkeypatch.setattr(
        rag_bridge,
        "run_cli",
        lambda *a, **k: {
            "ok": True,
            "hits": [{"filename": f"t-{tid}.md", "chunk_text": "texto recuperado apos erro", "score": 0.9}],
        },
    )
    res = rag_bridge.remember("recuperado")
    assert [h["transcription_id"] for h in res["hits"]] == [tid]


def test_defect_r2_exhausted_rag_error_without_posterior_done_is_failed_and_excluded_from_remember(
    iso_src, monkeypatch
):
    """EV-898 #2(c): An exhausted error WITHOUT a posterior 'done' job is a definitive failure:
    not pending, still excluded from remember, status='failed' with own label, and active text fallback works."""
    from core import rag_bridge
    from database import get_pending_rag_transcription_ids, has_pending_rag_job

    vid = add_video("https://example.com/exh_fail", title="Exhausted Permanent Fail")
    tid = save_transcription(vid, "texto completo disponivel", language="pt", model="small")

    conn = sqlite3.connect(str(Config().db_path))
    conn.execute("DELETE FROM rag_index_jobs WHERE transcription_id = ?", (tid,))
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts, last_error) "
        "VALUES (?, 'index', 'error', 3, 'permanent failure')",
        (tid,),
    )
    conn.commit()
    conn.close()

    assert has_pending_rag_job(tid) is False
    assert tid not in get_pending_rag_transcription_ids()

    st = rag_bridge.memory_status_for_transcription(tid)
    assert st["status"] == "failed"
    assert st["updating"] is False
    assert st["label"] != "Atualizada" and st["label"] != "Memória em atualização"
    assert st["fallback_full_text"] == "texto completo disponivel"

    monkeypatch.setattr(rag_bridge, "ensure_memory_base", lambda **k: {"ok": True})
    monkeypatch.setattr(rag_bridge, "process_queue", lambda **k: {"ok": True, "processed": 0})
    monkeypatch.setattr(
        rag_bridge,
        "run_cli",
        lambda *a, **k: {
            "ok": True,
            "hits": [{"filename": f"t-{tid}.md", "chunk_text": "stale hit", "score": 0.9}],
        },
    )
    res = rag_bridge.remember("stale")
    assert res["hits"] == []
    assert res["context"] == ""


def test_defect_r2_save_enqueues_index_despite_exhausted_error_pending_forget_or_running_index(iso_src):
    """EV-898 #2(d): on_transcription_saved must ALWAYS enqueue a new queued 'index' job when
    there is an exhausted error, a pending 'forget', or a 'running' index (reusing only an
    already-queued 'index'); on_transcription_deleted must ALWAYS guarantee a queued 'forget'."""
    from core import rag_bridge

    vid = add_video("https://example.com/enqueue_cases", title="Enqueue Cases")
    tid = save_transcription(vid, "texto inicial", language="pt", model="small")

    def _queued_count(op: str) -> int:
        c = sqlite3.connect(str(Config().db_path))
        n = c.execute(
            "SELECT COUNT(*) FROM rag_index_jobs WHERE transcription_id = ? AND op = ? AND status = 'queued'",
            (tid, op),
        ).fetchone()[0]
        c.close()
        return int(n)

    # Case 1: exhausted error -> on_transcription_saved MUST enqueue a new queued index
    conn = sqlite3.connect(str(Config().db_path))
    conn.execute("DELETE FROM rag_index_jobs WHERE transcription_id = ?", (tid,))
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts) VALUES (?, 'index', 'error', 3)",
        (tid,),
    )
    conn.commit()
    conn.close()
    rag_bridge.on_transcription_saved(tid)
    assert _queued_count("index") == 1

    # Calling again while an index is already 'queued' reuses it (no duplicate queued index)
    rag_bridge.on_transcription_saved(tid)
    assert _queued_count("index") == 1

    # Case 2: pending 'forget' -> on_transcription_saved MUST enqueue a new queued index
    conn = sqlite3.connect(str(Config().db_path))
    conn.execute("DELETE FROM rag_index_jobs WHERE transcription_id = ?", (tid,))
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts) VALUES (?, 'forget', 'queued', 0)",
        (tid,),
    )
    conn.commit()
    conn.close()
    rag_bridge.on_transcription_saved(tid)
    assert _queued_count("index") == 1

    # Case 3: 'running' index -> on_transcription_saved MUST enqueue a new queued index
    conn = sqlite3.connect(str(Config().db_path))
    conn.execute("DELETE FROM rag_index_jobs WHERE transcription_id = ?", (tid,))
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts) VALUES (?, 'index', 'running', 1)",
        (tid,),
    )
    conn.commit()
    conn.close()
    rag_bridge.on_transcription_saved(tid)
    assert _queued_count("index") == 1

    # Case 4: on_transcription_deleted with queued index still guarantees a queued forget
    rag_bridge.on_transcription_deleted(tid)
    assert _queued_count("forget") == 1


def test_control_r2_retryable_rag_error_with_remaining_attempts_counts_as_pending(iso_src):
    """Control for EV-898 #2(a): error with attempts < max (even waiting on future next_attempt_at)
    still counts as pending and shows 'Memória em atualização'."""
    from core import rag_bridge
    from database import get_pending_rag_transcription_ids, has_pending_rag_job

    vid = add_video("https://example.com/retryable", title="Retryable Error")
    tid = save_transcription(vid, "texto em retry", language="pt", model="small")

    conn = sqlite3.connect(str(Config().db_path))
    conn.execute("DELETE FROM rag_index_jobs WHERE transcription_id = ?", (tid,))
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts, next_attempt_at) "
        "VALUES (?, 'index', 'error', 1, '2099-01-01 00:00:00')",
        (tid,),
    )
    conn.commit()
    conn.close()

    assert has_pending_rag_job(tid) is True
    assert tid in get_pending_rag_transcription_ids()
    st = rag_bridge.memory_status_for_transcription(tid)
    assert st["status"] == "updating"
    assert st["label"] == "Memória em atualização"


def test_defect_r2_delayed_forget_after_reactivation_does_not_remove_active_version(iso_src, monkeypatch):
    """EV-898 #4(a,b):
    - Scenario 1: A active -> switch to B -> forget(A) failed -> switch back to A -> index(A) done
      -> delayed forget(A) runs -> MUST NOT remove A from memory; finished as done with superseded last_result.
    - Scenario 2: Race window — A is reactivated DURING forget_transcription(A) -> final state
      guarantees A is re-indexed and present in memory."""
    from app.library import create_comparison_group, switch_active_version
    from core import rag_bridge

    vid = add_video("https://example.com/delayed_forget", title="Delayed Forget")
    cmp = create_comparison_group(
        vid,
        active_text="versao A ativa",
        alternative_text="versao B alternativa",
    )
    a_id, b_id = cmp["active_id"], cmp["alternative_id"]

    # Switch A -> B (enqueues forget(A) and index(B))
    switch_active_version(b_id)
    # Switch back B -> A (A is active again!)
    switch_active_version(a_id)

    # Simulate: forget(A) had failed once and is now ready to retry AFTER index(A) already succeeded
    conn = sqlite3.connect(str(Config().db_path))
    conn.execute("DELETE FROM rag_index_jobs")
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts, next_attempt_at) "
        "VALUES (?, 'forget', 'error', 1, '2000-01-01 00:00:00')",
        (a_id,),
    )
    forget_job_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts, last_result) "
        "VALUES (?, 'index', 'done', 1, 'indexed')",
        (a_id,),
    )
    conn.commit()
    conn.close()

    in_memory = {a_id}
    monkeypatch.setattr(rag_bridge, "ensure_memory_base", lambda **k: {"ok": True})

    def _fake_forget(tid):
        in_memory.discard(int(tid))
        return {"transcription_id": tid, "status": "forgotten"}

    def _fake_index(tid, **k):
        in_memory.add(int(tid))
        return {"transcription_id": tid, "status": "indexed"}

    monkeypatch.setattr(rag_bridge, "forget_transcription", _fake_forget)
    monkeypatch.setattr(rag_bridge, "index_transcription", _fake_index)

    rag_bridge.process_queue(max_jobs=10)

    # A MUST still be in memory, and the delayed forget job must be marked done/superseded
    assert a_id in in_memory, "Delayed forget removed reactivated active version A from memory!"
    conn = sqlite3.connect(str(Config().db_path))
    row = conn.execute(
        "SELECT status, last_result FROM rag_index_jobs WHERE id = ?", (forget_job_id,)
    ).fetchone()
    conn.close()
    assert row[0] == "done"
    assert row[1] and "superseded" in row[1]

    # Scenario 2: race window — B is active when forget(A) starts, then A is reactivated mid-forget!
    switch_active_version(b_id)
    conn = sqlite3.connect(str(Config().db_path))
    conn.execute("DELETE FROM rag_index_jobs")
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts) VALUES (?, 'forget', 'queued', 0)",
        (a_id,),
    )
    conn.commit()
    conn.close()

    def _racy_forget(tid):
        in_memory.discard(int(tid))
        # Concurrently reactivate A while forget(A) is executing!
        switch_active_version(a_id)
        return {"transcription_id": tid, "status": "forgotten"}

    monkeypatch.setattr(rag_bridge, "forget_transcription", _racy_forget)
    rag_bridge.process_queue(max_jobs=1)
    assert a_id in in_memory, "Race window: A reactivated during forget(A) was NOT restored to memory!"


def test_control_r2_delayed_index_on_inactive_or_deleted_and_forget_of_inactive_with_auto_index_off(
    iso_src, monkeypatch
):
    """Control for EV-898 #4(c,d):
    - Delayed index on inactive/deleted transcription does NOT add it to memory (and mid-index
      deactivation removes it).
    - Forget of truly inactive version DOES remove it even when rag_index_on_save='0'."""
    from app.library import create_comparison_group
    from core import rag_bridge

    vid = add_video("https://example.com/ctrl_forget", title="Control Forget & Index")
    cmp = create_comparison_group(
        vid,
        active_text="versao ativa",
        alternative_text="versao inativa",
    )
    a_id, b_id = cmp["active_id"], cmp["alternative_id"]

    # Auto-indexing disabled
    set_setting("rag_index_on_save", "0")

    in_memory = {a_id, b_id}
    monkeypatch.setattr(rag_bridge, "ensure_memory_base", lambda **k: {"ok": True})
    monkeypatch.setattr(
        rag_bridge,
        "run_cli",
        lambda args, **k: (
            in_memory.discard(b_id) if args[:2] == ["docs", "delete"] else None,
            {"ok": True},
        )[1],
    )

    # 1. Delayed index on inactive B must forget B, never index it
    out_idx = rag_bridge.index_transcription(b_id)
    assert out_idx["status"] == "forgotten"
    assert b_id not in in_memory

    # 2. Delayed forget on inactive B with rag_index_on_save='0' removes B
    in_memory.add(b_id)
    conn = sqlite3.connect(str(Config().db_path))
    conn.execute("DELETE FROM rag_index_jobs")
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts) VALUES (?, 'forget', 'queued', 0)",
        (b_id,),
    )
    conn.commit()
    conn.close()

    rag_bridge.process_queue(max_jobs=5)
    assert b_id not in in_memory


def test_defect_r2_superseded_forget_does_not_clear_exhausted_index_error(iso_src, monkeypatch):
    """Ajuste 2: An exhausted 'index' error followed by a superseded 'forget'
    (status='done', last_result='superseded_active') must stay 'failed' and remain
    excluded from remember; only a real posterior 'index' done returns it to 'ready'."""
    from core import rag_bridge

    vid = add_video("https://example.com/superseded_err", title="Superseded Forget After Fail")
    tid = save_transcription(vid, "texto nao indexado ainda", language="pt", model="small")

    conn = sqlite3.connect(str(Config().db_path))
    conn.execute("DELETE FROM rag_index_jobs WHERE transcription_id = ?", (tid,))
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts, last_error) "
        "VALUES (?, 'index', 'error', 3, 'index failed permanently')",
        (tid,),
    )
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts, last_result) "
        "VALUES (?, 'forget', 'done', 1, 'superseded_active')",
        (tid,),
    )
    conn.commit()
    conn.close()

    st_before = rag_bridge.memory_status_for_transcription(tid)
    assert st_before["status"] == "failed", f"superseded_active hid exhausted error: {st_before!r}"
    assert st_before["label"] == "Falha ao atualizar a memória"
    assert st_before["fallback_full_text"] == "texto nao indexado ainda"

    monkeypatch.setattr(rag_bridge, "ensure_memory_base", lambda **k: {"ok": True})
    monkeypatch.setattr(rag_bridge, "process_queue", lambda **k: {"ok": True, "processed": 0})
    monkeypatch.setattr(
        rag_bridge,
        "run_cli",
        lambda *a, **k: {
            "ok": True,
            "hits": [{"filename": f"t-{tid}.md", "chunk_text": "stale hit", "score": 0.9}],
        },
    )
    res_before = rag_bridge.remember("stale")
    assert res_before["hits"] == []

    # After a real posterior index 'done', it returns to 'ready' and is accepted in remember
    conn = sqlite3.connect(str(Config().db_path))
    conn.execute(
        "INSERT INTO rag_index_jobs (transcription_id, op, status, attempts, last_result) "
        "VALUES (?, 'index', 'done', 1, 'indexed')",
        (tid,),
    )
    conn.commit()
    conn.close()

    st_after = rag_bridge.memory_status_for_transcription(tid)
    assert st_after["status"] == "ready"
    assert st_after["label"] == "Atualizada"
    res_after = rag_bridge.remember("stale")
    assert [h["transcription_id"] for h in res_after["hits"]] == [tid]
