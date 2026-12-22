"""Regression tests for GUI-PERF-016:
  - EV-837 (ISS-GUI-RESTORE-STALE): Reloading all SettingsTab fields after guarded DB restore
    (normal & corrupt-destination paths), without writing to DB, applying restored theme,
    handling missing keys (no 'None' text), rounding non-exact minutes, and isolating reload errors.
  - EV-838 (ISS-GUI-FILE-FILTER): Real Tk Linux file dialog filters for video/audio/all
    (lowercase + uppercase + extensionless '*') in download_tab, settings_tab, and app._import_list.

Organized into two sections:
  A. Defect reproduction tests (`test_defect_*`): fail on pre-016 code on behavioral assertions.
  B. Control tests (`test_control_*`): pass both before and after GUI-PERF-016.
"""

from __future__ import annotations

import sqlite3
import tkinter as tk
from pathlib import Path
from tkinter import filedialog

_REAL_ASKOPENFILENAME = filedialog.askopenfilename

import pytest

import database
from app import jobs as jobs_mod
from config import Config
from database import (
    CorruptDatabaseError,
    get_setting,
    init_database,
    set_setting,
    set_settings_bulk,
)
from utils.backup import backup_database


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Fully isolated temporary DB and HOME (mirrors tests/test_gui_tabs_perf.py)."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    db = tmp_path / "gui-016.db"
    cfg = Config()
    monkeypatch.setattr(cfg, "db_path", db)
    monkeypatch.setattr(cfg, "data_dir", tmp_path)
    Config._instance = cfg
    init_database()

    monkeypatch.setattr("gui.app.start_worker_loop", lambda: None)
    monkeypatch.setattr(jobs_mod, "start_worker_loop", lambda: None)
    jobs_mod.stop_worker_loop(timeout=1.0)
    yield tmp_path, db
    jobs_mod.stop_worker_loop(timeout=1.0)


@pytest.fixture
def tk_app(isolated_env):
    _tmp_path, _db = isolated_env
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


# Complete map of every setting key saved by SettingsTab._save_settings:
# key -> (live_value_before_restore, backup_value_to_restore)
ALL_SETTINGS_DIFF = {
    "ffmpeg_path": ("/live/ffmpeg", "/backup/ffmpeg"),
    "whisper_cli": ("/live/whisper-cli", "/backup/whisper-cli"),
    "whisper_model": ("/live/ggml-base.bin", "/backup/ggml-small.bin"),
    "output_dir": ("/live/out", "/backup/out"),
    "cookies_path": ("/live/cookies.txt", "/backup/cookies.txt"),
    "whisper_language": ("english", "spanish"),
    "asr_audio_preprocess": ("light", "speech"),
    "whisper_long_audio_threshold_seconds": ("900", "125"),  # non-exact minute (2.08333 min)
    "whisper_chunk_seconds": ("420", "185"),  # non-exact minute (3.08333 min)
    "whisper_chunk_overlap_seconds": ("7", "12"),
    "whisper_prefer_silence_chunks": ("1", "0"),
    "whisper_vad_enabled": ("1", "0"),
    "whisper_vad_model": ("/live/vad.bin", "/backup/vad.bin"),
    "whisper_max_context": ("0", "64"),
    "whisper_suppress_nst": ("1", "0"),
    "keep_audio": ("0", "1"),
    "keep_video": ("0", "1"),
    "video_download_best_quality": ("0", "1"),
    "audio_download_best_quality": ("0", "1"),
    "whisper_threads": ("2", "6"),
    "whisper_beam_size": ("2", "5"),
    "whisper_best_of": ("2", "4"),
    "whisper_use_gpu": ("0", "1"),
    "theme": ("Light (Custom)", "Dark (Custom)"),
    "notifications_enabled": ("0", "1"),
    "use_streaming_pipeline": ("0", "1"),
    "ollama_url": ("http://live:11434", "http://backup:11434"),
    "ollama_model": ("llama3:live", "mistral:backup"),
    "transcript_improvement_model": ("qwen:live", "phi4:backup"),
    "rag_enabled": ("1", "0"),
    "rag_embedding_provider": ("hash", "ollama"),
    "rag_embedding_model": ("embed-live", "embed-backup"),
    "rag_sqlite_cli": ("/live/rag-sqlite", "/backup/rag-sqlite"),
}


def _read_ui_snapshot(tab) -> dict:
    """Read every SettingsTab Tk variable into a plain dict."""
    return {
        "ffmpeg_var": tab.ffmpeg_var.get(),
        "whisper_cli_var": tab.whisper_cli_var.get(),
        "whisper_model_var": tab.whisper_model_var.get(),
        "output_dir_var": tab.output_dir_var.get(),
        "cookies_var": tab.cookies_var.get(),
        "language_var": tab.language_var.get(),
        "asr_preprocess_var": tab.asr_preprocess_var.get(),
        "chunk_threshold_minutes_var": tab.chunk_threshold_minutes_var.get(),
        "chunk_minutes_var": tab.chunk_minutes_var.get(),
        "chunk_overlap_var": tab.chunk_overlap_var.get(),
        "prefer_silence_chunks_var": tab.prefer_silence_chunks_var.get(),
        "vad_enabled_var": tab.vad_enabled_var.get(),
        "vad_model_var": tab.vad_model_var.get(),
        "max_context_var": tab.max_context_var.get(),
        "suppress_nst_var": tab.suppress_nst_var.get(),
        "keep_audio_var": tab.keep_audio_var.get(),
        "keep_video_var": tab.keep_video_var.get(),
        "video_best_quality_var": tab.video_best_quality_var.get(),
        "audio_best_quality_var": tab.audio_best_quality_var.get(),
        "threads_var": tab.threads_var.get(),
        "beam_var": tab.beam_var.get(),
        "best_of_var": tab.best_of_var.get(),
        "use_gpu_var": tab.use_gpu_var.get(),
        "theme_var": tab.theme_var.get(),
        "notifications_var": tab.notifications_var.get(),
        "streaming_var": tab.streaming_var.get(),
        "ollama_url_var": tab.ollama_url_var.get(),
        "ollama_model_var": tab.ollama_model_var.get(),
        "transcript_improvement_model_var": tab.transcript_improvement_model_var.get(),
        "rag_enabled_var": tab.rag_enabled_var.get(),
        "rag_provider_var": tab.rag_provider_var.get(),
        "rag_model_var": tab.rag_model_var.get(),
        "rag_cli_var": tab.rag_cli_var.get(),
    }


def _inspect_real_tk_file_dialog(root: tk.Tk, initialdir: Path, filetypes) -> dict[str, list[str]]:
    """Open the REAL Tk open-file dialog on Linux and read the visible filenames
    listed in Tk's IconList canvas for every filter entry."""
    results: dict[str, list[str]] = {}
    err_holder: list[BaseException] = []

    def probe():
        dlg = ".__tk_filedialog"
        if not root.tk.call("winfo", "exists", dlg):
            root.after(20, probe)
            return
        try:
            icons = root.tk.call("set", "::tk::dialog::file::__tk_filedialog(icons)")
            canvas = f"{icons}.cHull.canvas"

            def visible_files() -> list[str]:
                names = []
                for cid in root.tk.splitlist(root.tk.call(canvas, "find", "all")):
                    if root.tk.call(canvas, "type", cid) == "text":
                        names.append(root.tk.call(canvas, "itemcget", cid, "-text"))
                return sorted(names)

            type_menu = root.tk.call("set", "::tk::dialog::file::__tk_filedialog(typeMenu)")
            last_idx = int(root.tk.call(type_menu, "index", "end"))
            for i in range(last_idx + 1):
                label = root.tk.call(type_menu, "entrycget", i, "-label")
                root.tk.call(type_menu, "invoke", i)
                root.update()
                results[label] = visible_files()
        except BaseException as exc:
            err_holder.append(exc)
        finally:
            try:
                root.tk.call("::tk::dialog::file::CancelCmd", dlg)
            except Exception:
                pass

    root.after(40, probe)
    _REAL_ASKOPENFILENAME(parent=root, initialdir=str(initialdir), filetypes=filetypes)
    if err_holder:
        raise err_holder[0]
    return results


# ===========================================================================
# SECTION A — Defect reproduction tests (fail on pre-016 code)
# ===========================================================================


@pytest.mark.parametrize("path_kind", ["normal", "corrupt"])
def test_defect_restore_reloads_all_settings_and_preserves_on_resave(
    isolated_env, monkeypatch, path_kind
):
    """EV-837: Restoring a backup (both normal and corrupt-destination paths) must reload EVERY
    key written by _save_settings before showing success, apply restored theme without writing to
    DB, perform zero DB writes during reload, and keep all restored values on subsequent _save_settings."""
    tmp_path, db = isolated_env

    # 1. Seed backup values and create backup file
    backup_vals = {k: v[1] for k, v in ALL_SETTINGS_DIFF.items()}
    set_settings_bulk(backup_vals)
    bkp_dir = tmp_path / "backups"
    bkp_dir.mkdir()
    backup_path = backup_database(str(bkp_dir))

    # 2. Switch live DB to completely different values and open real Tk app
    live_vals = {k: v[0] for k, v in ALL_SETTINGS_DIFF.items()}
    set_settings_bulk(live_vals)

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    from gui.app import YouTubeTranscriberApp

    app = YouTubeTranscriberApp(root)
    tab = app.settings_tab
    try:
        # Assert ALL_SETTINGS_DIFF covers 100% of keys saved by _save_settings
        captured_keys = {}
        orig_bulk = database.set_settings_bulk

        def spy_bulk(updates):
            captured_keys.update(updates)
            return orig_bulk(updates)

        monkeypatch.setattr("gui.tabs.settings_tab.set_settings_bulk", spy_bulk)
        monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showinfo", lambda *a, **k: None)
        monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showerror", lambda *a, **k: None)
        tab._save_settings()
        assert set(captured_keys.keys()) == set(ALL_SETTINGS_DIFF.keys()), (
            f"Test coverage mismatch with _save_settings keys: "
            f"missing={set(captured_keys) - set(ALL_SETTINGS_DIFF)}, "
            f"extra={set(ALL_SETTINGS_DIFF) - set(captured_keys)}"
        )

        # If corrupt path, corrupt live DB file right before restore
        if path_kind == "corrupt":
            db.write_bytes(b"CORRUPTED_LIVE_DB_BYTES" * 200)

        # Track theme changes, showinfo order, and DB write SQL during reload
        theme_applied = []
        orig_change_theme = tab._change_theme

        def spy_change_theme(*a, **k):
            theme_applied.append(tab.theme_var.get())
            return orig_change_theme(*a, **k)

        monkeypatch.setattr(tab, "_change_theme", spy_change_theme)

        ui_at_showinfo = {}
        infos = []
        errors = []
        warnings = []

        def spy_showinfo(title, msg):
            infos.append((title, msg))
            ui_at_showinfo["threads"] = tab.threads_var.get()
            ui_at_showinfo["theme"] = tab.theme_var.get()

        monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showinfo", spy_showinfo)
        monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showerror", lambda t, m: errors.append((t, m)))
        monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showwarning", lambda t, m: warnings.append((t, m)))
        monkeypatch.setattr("gui.tabs.settings_tab.filedialog.askopenfilename", lambda **k: str(backup_path))
        monkeypatch.setattr("gui.tabs.settings_tab.messagebox.askyesno", lambda *a, **k: True)

        # Trace DB writes AFTER restore_database_guarded returns (i.e. during reload)
        write_sql_during_reload = []
        in_reload = {"flag": False}
        orig_restore = database.restore_database_guarded
        orig_connect = database._connect

        def wrapped_restore(*a, **k):
            res = orig_restore(*a, **k)
            in_reload["flag"] = True
            return res

        def traced_connect(*a, **k):
            conn = orig_connect(*a, **k)
            if in_reload["flag"]:
                def _cb(sql):
                    verb = sql.strip().split()[0].upper() if sql.strip() else ""
                    if verb in ("INSERT", "UPDATE", "DELETE", "REPLACE"):
                        write_sql_during_reload.append(sql)
                conn.set_trace_callback(_cb)
            return conn

        monkeypatch.setattr("gui.tabs.settings_tab.restore_database_guarded", wrapped_restore)
        monkeypatch.setattr(database, "_connect", traced_connect)

        tab._restore_database()
        in_reload["flag"] = False

        assert errors == [], f"Unexpected errors: {errors}"
        assert warnings == [], f"Unexpected warnings: {warnings}"
        assert len(infos) == 1, f"Expected 1 info dialog, got {infos}"
        # Reload must have happened BEFORE showinfo
        assert ui_at_showinfo.get("threads") == "6", (
            f"UI was not reloaded before showinfo: threads={ui_at_showinfo.get('threads')!r}"
        )
        assert ui_at_showinfo.get("theme") == "Dark (Custom)"
        assert theme_applied == ["Dark (Custom)"], f"Theme was not applied on reload: {theme_applied}"
        assert write_sql_during_reload == [], (
            f"Reload must not write to DB, observed: {write_sql_during_reload}"
        )

        # Verify every UI variable matches restored backup
        assert tab.ffmpeg_var.get() == "/backup/ffmpeg"
        assert tab.whisper_cli_var.get() == "/backup/whisper-cli"
        assert tab.whisper_model_var.get() == "/backup/ggml-small.bin"
        assert tab.output_dir_var.get() == "/backup/out"
        assert tab.cookies_var.get() == "/backup/cookies.txt"
        assert tab.language_var.get() == "spanish"
        assert tab.asr_preprocess_var.get() == "Fala"
        assert tab.chunk_overlap_var.get() == "12"
        assert tab.prefer_silence_chunks_var.get() is False
        assert tab.vad_enabled_var.get() is False
        assert tab.vad_model_var.get() == "/backup/vad.bin"
        assert tab.max_context_var.get() == "64"
        assert tab.suppress_nst_var.get() is False
        assert tab.keep_audio_var.get() is True
        assert tab.keep_video_var.get() is True
        assert tab.video_best_quality_var.get() is True
        assert tab.audio_best_quality_var.get() is True
        assert tab.threads_var.get() == "6"
        assert tab.beam_var.get() == "5"
        assert tab.best_of_var.get() == "4"
        assert tab.use_gpu_var.get() is True
        assert tab.theme_var.get() == "Dark (Custom)"
        assert tab.notifications_var.get() is True
        assert tab.streaming_var.get() is True
        assert tab.ollama_url_var.get() == "http://backup:11434"
        assert tab.ollama_model_var.get() == "mistral:backup"
        assert tab.transcript_improvement_model_var.get() == "phi4:backup"
        assert tab.rag_enabled_var.get() is False
        assert tab.rag_provider_var.get() == "ollama"
        assert tab.rag_model_var.get() == "embed-backup"
        assert tab.rag_cli_var.get() == "/backup/rag-sqlite"

        # Now save WITHOUT editing and confirm ALL 33 values remain identical in DB
        monkeypatch.setattr(database, "_connect", orig_connect)
        monkeypatch.setattr("gui.tabs.settings_tab.set_settings_bulk", orig_bulk)
        tab._save_settings()
        assert errors == [], f"Unexpected errors on resave: {errors}"
        for key, expected in backup_vals.items():
            actual = get_setting(key)
            assert actual == expected, (
                f"[{path_kind}] Key {key!r} drifted after restore + resave: "
                f"expected={expected!r}, actual={actual!r}"
            )
    finally:
        app._begin_shutdown()
        try:
            root.destroy()
        except tk.TclError:
            pass


def test_defect_restore_handles_missing_keys_without_none_and_non_exact_minutes(
    tk_app, isolated_env, monkeypatch
):
    """Restoring a backup with missing settings keys must never display literal 'None',
    and saving without editing must preserve non-exact minute durations (125 s, 185 s)."""
    tmp_path, db = isolated_env
    tab = tk_app.settings_tab

    # Build a valid backup with non-exact minutes and several keys deleted
    bkp_dir = tmp_path / "bkp_missing"
    bkp_dir.mkdir()
    set_settings_bulk({
        "whisper_long_audio_threshold_seconds": "125",
        "whisper_chunk_seconds": "185",
    })
    backup_path = Path(backup_database(str(bkp_dir)))

    # Delete keys directly from backup DB so get_setting returns None after restore
    deleted_keys = [
        "ffmpeg_path",
        "whisper_cli",
        "whisper_model",
        "output_dir",
        "cookies_path",
        "whisper_language",
        "whisper_vad_model",
        "ollama_url",
        "ollama_model",
        "whisper_threads",
        "whisper_beam_size",
        "whisper_best_of",
        "theme",
        "asr_audio_preprocess",
    ]
    conn = sqlite3.connect(str(backup_path))
    conn.executemany("DELETE FROM settings WHERE key = ?", [(k,) for k in deleted_keys])
    conn.commit()
    conn.close()

    # Put non-empty values in live UI before restore
    tab.ffmpeg_var.set("/live/ffmpeg")
    tab.ollama_url_var.set("http://live:11434")
    tab.chunk_threshold_minutes_var.set("15")
    tab.chunk_minutes_var.set("7")

    errors = []
    monkeypatch.setattr("gui.tabs.settings_tab.filedialog.askopenfilename", lambda **k: str(backup_path))
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showinfo", lambda *a, **k: None)
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showerror", lambda t, m: errors.append((t, m)))

    tab._restore_database()
    assert errors == []

    # No StringVar may contain literal "None"
    snap = _read_ui_snapshot(tab)
    for var_name, val in snap.items():
        if isinstance(val, str):
            assert val != "None", f"{var_name} displayed literal 'None' after restore"

    assert tab.ffmpeg_var.get() == ""
    assert tab.ollama_url_var.get() == ""
    assert tab.theme_var.get() == "Light (Custom)"
    assert tab.asr_preprocess_var.get() == "Desligado"

    # Saving without editing must round 2.08333 min -> 125 s and 3.08333 min -> 185 s (not 124/184)
    tab._save_settings()
    assert errors == []
    assert get_setting("whisper_long_audio_threshold_seconds") == "125"
    assert get_setting("whisper_chunk_seconds") == "185"


def test_defect_reload_failure_after_successful_restore_keeps_fields_and_reports_reload_error(
    tk_app, isolated_env, monkeypatch
):
    """If restore_database_guarded succeeds but reloading settings fails, the user must be told
    the backup was restored while reload failed (NOT 'Erro no restore' and NOT corrupt-DB prompt),
    and all UI fields must keep their pre-restore values."""
    tmp_path, _db = isolated_env
    tab = tk_app.settings_tab

    set_setting("whisper_threads", "7")
    bkp_dir = tmp_path / "bkp_reload_fail"
    bkp_dir.mkdir()
    backup_path = backup_database(str(bkp_dir))

    set_setting("whisper_threads", "2")
    tab.ffmpeg_var.set("/unsaved/ffmpeg")
    tab.threads_var.set("9")
    tab.use_gpu_var.set(True)
    before_snap = _read_ui_snapshot(tab)

    orig_get_setting = database.get_setting
    call_count = {"n": 0}
    restore_done = {"ok": False}
    orig_restore = database.restore_database_guarded

    def wrapped_restore(*a, **k):
        res = orig_restore(*a, **k)
        restore_done["ok"] = True
        return res

    def flaky_get_setting(key):
        if restore_done["ok"]:
            call_count["n"] += 1
            if call_count["n"] >= 5:
                raise RuntimeError("simulated settings read error during reload")
        return orig_get_setting(key)

    errors = []
    warnings = []
    infos = []
    asks = []
    monkeypatch.setattr("gui.tabs.settings_tab.filedialog.askopenfilename", lambda **k: str(backup_path))
    monkeypatch.setattr("gui.tabs.settings_tab.restore_database_guarded", wrapped_restore)
    monkeypatch.setattr("gui.tabs.settings_tab.get_setting", flaky_get_setting)
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showerror", lambda t, m: errors.append((t, m)))
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showwarning", lambda t, m: warnings.append((t, m)))
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showinfo", lambda t, m: infos.append((t, m)))
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.askyesno", lambda t, m: asks.append((t, m)) or False)

    tab._restore_database()

    # Restore succeeded on disk
    assert orig_get_setting("whisper_threads") == "7"
    # Must NOT show "Erro no restore" or corrupt-DB askyesno
    assert asks == [], f"Reload failure must not trigger corrupt-DB prompt: {asks}"
    assert not any("restore" in t.lower() and "erro" in t.lower() for t, _ in errors), (
        f"Reload failure wrongly reported as restore error: {errors}"
    )
    # Must explicitly inform that backup was restored but reload failed
    all_notices = warnings + errors
    assert all_notices, "Expected warning/error informing that reload failed after restore"
    combined = " ".join(f"{t} {m}" for t, m in all_notices).lower()
    assert "recarregar" in combined and "restaurado" in combined, (
        f"Notice must explain restore succeeded but reload failed: {all_notices}"
    )
    assert infos == [], f"Should not show plain success when reload failed: {infos}"
    # Every UI field must remain untouched
    assert _read_ui_snapshot(tab) == before_snap


def test_defect_download_local_file_filter_lists_media_and_all_in_real_tk_dialog(
    tk_app, tmp_path, monkeypatch
):
    """EV-838: In real Tk on Linux, download_tab._process_local_file filters must list
    lowercase & uppercase video/audio files under Video/Audio and ALL files (including
    extensionless) under Todos."""
    sample_dir = tmp_path / "media_samples"
    sample_dir.mkdir()
    video_files = [
        "v1.mp4", "V2.MP4", "v3.mkv", "V4.MKV", "v5.mov", "V6.MOV",
        "v7.webm", "V8.WEBM", "v9.avi", "V10.AVI",
    ]
    audio_files = [
        "a1.wav", "A2.WAV", "a3.mp3", "A4.MP3", "a5.m4a", "A6.M4A",
        "a7.aac", "A8.AAC", "a9.flac", "A10.FLAC", "a11.ogg", "A12.OGG",
    ]
    other_files = ["readme.pdf", "ffmpeg_no_ext"]
    for name in video_files + audio_files + other_files:
        (sample_dir / name).write_bytes(b"x")

    captured = {}
    monkeypatch.setattr(
        "gui.tabs.download_tab.filedialog.askopenfilename",
        lambda **kwargs: captured.update(kwargs) or "",
    )
    tk_app.download_tab._process_local_file()
    filetypes = captured["filetypes"]

    listed = _inspect_real_tk_file_dialog(tk_app.root, sample_dir, filetypes)
    assert len(listed) == 3, f"Expected 3 filters (Video, Audio, Todos), got {list(listed.keys())}"

    video_key = next(k for k in listed if k.startswith("Video"))
    audio_key = next(k for k in listed if k.startswith("Audio"))
    all_key = next(k for k in listed if k.startswith("Todos"))

    assert listed[video_key] == sorted(video_files), (
        f"Video filter mismatch in real Tk dialog: {listed[video_key]}"
    )
    assert listed[audio_key] == sorted(audio_files), (
        f"Audio filter mismatch in real Tk dialog: {listed[audio_key]}"
    )
    assert listed[all_key] == sorted(video_files + audio_files + other_files), (
        f"Todos filter must list extensionless files too: {listed[all_key]}"
    )


def test_defect_settings_and_app_file_filters_list_extensionless_and_uppercase_in_real_tk_dialog(
    tk_app, tmp_path, monkeypatch
):
    """EV-838: Real Tk file dialogs in settings_tab (FFmpeg, Whisper CLI, Model, Cookies,
    VAD, Restore DB) and app._import_list must list extensionless executables under Todos
    and both lowercase and uppercase files under specific filters."""
    sample_dir = tmp_path / "selectors"
    sample_dir.mkdir()
    all_names = [
        "ffmpeg",
        "whisper-cli",
        "tool.exe",
        "TOOL.EXE",
        "ggml-small.bin",
        "VAD.BIN",
        "cookies.txt",
        "URLS.TXT",
        "backup.db",
        "BACKUP.DB",
        "other.xyz",
    ]
    for name in all_names:
        (sample_dir / name).write_bytes(b"x")

    tab = tk_app.settings_tab

    # 1. Capture restore DB filetypes
    restore_ft = {}
    monkeypatch.setattr(
        "gui.tabs.settings_tab.filedialog.askopenfilename",
        lambda **kw: restore_ft.update(kw) or "",
    )
    tab._restore_database()
    listed_db = _inspect_real_tk_file_dialog(tk_app.root, sample_dir, restore_ft["filetypes"])
    db_key = next(k for k in listed_db if k.startswith("Banco SQLite"))
    all_db_key = next(k for k in listed_db if k.startswith("Todos"))
    assert listed_db[db_key] == sorted(["backup.db", "BACKUP.DB"])
    assert "ffmpeg" in listed_db[all_db_key] and "whisper-cli" in listed_db[all_db_key]

    # 2. Capture all _browse_file button filetypes in settings_tab by invoking their commands
    browse_calls = []
    monkeypatch.setattr(
        tab,
        "_browse_file",
        lambda var, filetypes: browse_calls.append((var, filetypes)),
    )

    def invoke_browse_buttons(widget):
        for child in widget.winfo_children():
            if isinstance(child, tk.Widget):
                try:
                    if child.cget("text") == "Arquivo...":
                        child.invoke()
                except tk.TclError:
                    pass
                invoke_browse_buttons(child)

    invoke_browse_buttons(tab)
    assert len(browse_calls) == 5, f"Expected 5 'Arquivo...' browse buttons, found {len(browse_calls)}"

    for var, ftypes in browse_calls:
        listed = _inspect_real_tk_file_dialog(tk_app.root, sample_dir, ftypes)
        all_k = next(k for k in listed if k.startswith("Todos"))
        assert listed[all_k] == sorted(all_names), (
            f"Todos filter in settings_tab hid extensionless executables: {listed[all_k]}"
        )
        if var is tab.ffmpeg_var or var is tab.whisper_cli_var:
            exe_k = next(k for k in listed if k.startswith("Executavel"))
            assert listed[exe_k] == sorted(["tool.exe", "TOOL.EXE"])
        elif var is tab.whisper_model_var or var is tab.vad_model_var:
            bin_k = next(k for k in listed if "Modelo" in k)
            assert listed[bin_k] == sorted(["ggml-small.bin", "VAD.BIN"])
        elif var is tab.cookies_var:
            txt_k = next(k for k in listed if k.startswith("Cookies"))
            assert listed[txt_k] == sorted(["cookies.txt", "URLS.TXT"])

    # 3. Capture app._import_list filetypes
    import_ft = {}
    monkeypatch.setattr(
        "gui.app.filedialog.askopenfilename",
        lambda **kw: import_ft.update(kw) or "",
    )
    tk_app._import_list()
    listed_imp = _inspect_real_tk_file_dialog(tk_app.root, sample_dir, import_ft["filetypes"])
    txt_k = next(k for k in listed_imp if k.startswith("Arquivo de Texto"))
    all_imp_k = next(k for k in listed_imp if k.startswith("Todos"))
    assert listed_imp[txt_k] == sorted(["cookies.txt", "URLS.TXT"])
    assert listed_imp[all_imp_k] == sorted(all_names)


# ===========================================================================
# SECTION B — Control tests (pass both before and after GUI-PERF-016)
# ===========================================================================


def test_control_aborted_or_failed_restore_preserves_unsaved_edits(
    tk_app, isolated_env, monkeypatch
):
    """Control: Unsaved edits in SettingsTab must stay completely intact when restore is
    blocked by active work, cancelled in file dialog, declined on corrupt DB, or fails."""
    tmp_path, _db = isolated_env
    tab = tk_app.settings_tab

    # Make unsaved edits across several field types
    tab.ffmpeg_var.set("/unsaved/ffmpeg")
    tab.threads_var.set("11")
    tab.use_gpu_var.set(True)
    tab.theme_var.set("Dark (Custom)")
    tab.asr_preprocess_var.set("Fala")
    expected_snap = _read_ui_snapshot(tab)

    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showwarning", lambda *a, **k: None)
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showerror", lambda *a, **k: None)
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.showinfo", lambda *a, **k: None)

    # 1. Blocked by active work
    monkeypatch.setattr(tk_app, "_is_busy", lambda: True)
    tab._restore_database()
    assert _read_ui_snapshot(tab) == expected_snap

    # 2. Cancelled file selection
    monkeypatch.setattr(tk_app, "_is_busy", lambda: False)
    monkeypatch.setattr("gui.tabs.settings_tab.filedialog.askopenfilename", lambda **k: "")
    tab._restore_database()
    assert _read_ui_snapshot(tab) == expected_snap

    # 3. Declined corrupt-DB confirmation
    dummy_bkp = tmp_path / "dummy.db"
    dummy_bkp.write_bytes(b"not-used")
    monkeypatch.setattr("gui.tabs.settings_tab.filedialog.askopenfilename", lambda **k: str(dummy_bkp))
    monkeypatch.setattr(
        "gui.tabs.settings_tab.restore_database_guarded",
        lambda *a, **k: (_ for _ in ()).throw(CorruptDatabaseError("corrupt")),
    )
    monkeypatch.setattr("gui.tabs.settings_tab.messagebox.askyesno", lambda *a, **k: False)
    tab._restore_database()
    assert _read_ui_snapshot(tab) == expected_snap

    # 4. Restore raises an error
    monkeypatch.setattr(
        "gui.tabs.settings_tab.restore_database_guarded",
        lambda *a, **k: (_ for _ in ()).throw(ValueError("invalid backup")),
    )
    tab._restore_database()
    assert _read_ui_snapshot(tab) == expected_snap


def test_control_legacy_minutes_conversion_preserved(isolated_env):
    """Control: Intentional legacy conversion in _minutes_setting (3600->600s=10 min,
    1800->300s=5 min) remains preserved."""
    from gui.tabs.settings_tab import SettingsTab

    set_setting("whisper_long_audio_threshold_seconds", "3600")
    set_setting("whisper_chunk_seconds", "1800")
    assert SettingsTab._minutes_setting("whisper_long_audio_threshold_seconds", 600) == "10"
    assert SettingsTab._minutes_setting("whisper_chunk_seconds", 300) == "5"
