"""
YouTube Transcriber - Interface Grafica
Ferramenta para download e transcricao de videos do YouTube

Processing goes through the shared application layer (app.jobs), same as CLI/API.
"""

import queue
import sqlite3
import threading
import time
import uuid
import os
import sys
import subprocess
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from database import init_database, get_setting
from utils.runtime_stats import CpuMonitor
from app.input_resolution import InputResolutionService
from app.interactions import (
    InteractionRequest,
    answer as answer_interaction,
    register_handler as register_interaction_handler,
    shutdown_interactions,
    unregister_handler as unregister_interaction_handler,
)
from app.jobs import (
    JobLogReader,
    cancel_job,
    create_job,
    get_job,
    has_active_work,
    list_stalled_jobs,
    request_exit_cancel,
    set_job_hooks,
    shutdown_worker_for_exit,
    start_worker_loop,
    terminate_stalled_job,
)
from app.queue import (
    add_items as queue_add_items,
    cancel_batch as queue_cancel_batch,
    cancel_gui_batch as queue_cancel_gui_batch,
    find_active_batch_id,
    get_batch_in_flight_ids,
    list_batch_items,
    process_queue as queue_process_queue,
    revert_batch_to_draft,
    revert_cancelled_job_to_draft,
)

from gui.tabs.download_tab import DownloadTab
from gui.tabs.queue_tab import QueueTab
from gui.tabs.history_tab import HistoryTab
from gui.tabs.settings_tab import SettingsTab
from gui.tabs.library_tab import LibraryTab
from gui.window_geometry import calculate_initial_geometry
from gui.widgets.treeview_style import apply_treeview_row_style


class YouTubeTranscriberApp:
    def __init__(self, root):
        self.root = root
        self.root.title("YouTube Transcriber")
        self._set_initial_geometry()
        self.root.minsize(1000, 650)
        self._set_window_icon()

        init_database()

        # Initialize confirmation/shutdown primitives BEFORE starting the worker loop so
        # any pre-existing queued batch gets confirm_callback registered before claiming.
        self.active_job_id = None
        self.active_batch_id = None
        self._active_batch_origin = None  # "direct" | "queue" | None
        self._batch_job_ids = []
        self._batch_any_success = False
        self._gui_cancel_revert_ids = set()
        self._cancel_revert_after_id = None
        self._log_reader = JobLogReader()
        self._poll_after_id = None
        self._cpu_monitor = None
        self._modern_stats = self._terminal = self._transfer_active = False
        self._last_speed_sample = None
        self._batch_accumulated_mb = 0.0
        self._current_item_download_mb = 0.0
        self.input_resolver = InputResolutionService()
        self._closing = threading.Event()
        self._confirm_lock = threading.Lock()
        self._pending_confirms = set()
        self._confirm_queue = queue.SimpleQueue()
        self._interaction_queue = queue.SimpleQueue()
        self._interaction_pending = threading.Event()
        self._confirm_pump_id = None
        self._idle_interaction_id = None
        self._stalled_lock = threading.Lock()
        self._stalled_check_inflight = False
        self._stalled_last_check = 0.0
        self._stalled_job = None
        self._stalled_dirty = threading.Event()
        self._stalled_term_notice = None

        # Register ONE process-wide interaction handler BEFORE starting worker loop or resuming jobs (V-07).
        register_interaction_handler(self._handle_interaction_request)

        existing_batch_id = find_active_batch_id()

        start_worker_loop()
        self._ensure_idle_interaction_check()

        self.style = ttk.Style()
        self.theme_text_config = {}
        self._apply_startup_theme()

        self._create_menu()
        self._create_notebook()
        self._setup_global_shortcuts()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Escape>", self._on_escape)

        if existing_batch_id:
            self._resume_watching_batch(existing_batch_id)
        self._refresh_stalled_async(force=True)

    def _set_window_icon(self):
        """Load assets/icon*.png for the window (taskbar + titlebar via _NET_WM_ICON)."""
        try:
            from pathlib import Path

            assets = Path(__file__).resolve().parents[1] / "assets"
            # Smaller sizes first: more reliable for Tk PhotoImage / X11 icon hints.
            # Load several and pass all to iconphoto so the DE can pick a size.
            names = (
                "icon-48.png",
                "icon-64.png",
                "icon-128.png",
                "icon-256.png",
                "icon.png",
                "icon-512.png",
            )
            images = []
            for name in names:
                path = assets / name
                if not path.is_file():
                    continue
                try:
                    images.append(tk.PhotoImage(file=str(path)))
                except tk.TclError:
                    continue
            if not images:
                return
            # Keep references so Tk does not GC the images
            self._icon_images = images
            self._icon_image = images[0]
            self.root.iconphoto(True, *images)
        except Exception:
            pass

    def _apply_startup_theme(self):
        """Apply polished light/dark theme (or native ttk) from settings."""
        from gui.themes import apply_app_theme

        theme = get_setting("theme") or "Light (Custom)"
        result = apply_app_theme(self.root, self.style, theme)
        self.theme_text_config = result.get("text") or {}
        apply_treeview_row_style(self.style)

    def _set_initial_geometry(self):
        geometry = calculate_initial_geometry(
            self.root.winfo_screenwidth(),
            self.root.winfo_screenheight(),
        )
        self.root.geometry(geometry)

    def _create_menu(self):
        menubar = tk.Menu(self.root)
        self.root.config(menu=menubar)

        file_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Arquivo", menu=file_menu)
        file_menu.add_command(label="Importar Lista (.txt)", command=self._import_list)
        file_menu.add_command(label="Abrir Pasta de Saida", command=self._open_output_dir)
        file_menu.add_separator()
        file_menu.add_command(label="Sair", command=self._on_close)

        help_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Ajuda", menu=help_menu)
        help_menu.add_command(label="Sobre", command=self._show_about)

    def _create_notebook(self):
        # Compact stalled-executor banner (hidden unless a stalled live executor is detected)
        self._stalled_banner = ttk.Frame(self.root)
        self._stalled_label = ttk.Label(self._stalled_banner, text="")
        self._stalled_label.pack(side=tk.LEFT, padx=(6, 8), pady=4)
        self._stalled_terminate_btn = ttk.Button(
            self._stalled_banner,
            text="Encerrar",
            command=self._on_terminate_stalled_clicked,
        )
        self._stalled_terminate_btn.pack(side=tk.RIGHT, padx=(4, 6), pady=2)
        self._stalled_banner_visible = False

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        self.download_tab = DownloadTab(self.notebook, self)
        self._compact_download = None
        self.download_tab.bind("<Configure>", self._fit_download_height, add="+")
        self.queue_tab = QueueTab(self.notebook, self)
        self.library_tab = LibraryTab(self.notebook, self)
        self.history_tab = HistoryTab(self.notebook, self)
        self.settings_tab = SettingsTab(self.notebook, self, self.style)

        self.tabs = {
            "download": self.download_tab,
            "queue": self.queue_tab,
            "library": self.library_tab,
            "history": self.history_tab,
            "settings": self.settings_tab,
        }

        self.notebook.add(self.download_tab, text="  Download  ")
        self.notebook.add(self.queue_tab, text="  Fila  ")
        self.notebook.add(self.library_tab, text="  Biblioteca  ")
        self.notebook.add(self.history_tab, text="  Historico  ")
        self.notebook.add(self.settings_tab, text="  Configuracoes  ")

    def _fit_download_height(self, event):
        """Keep the statistics and Cancel button visible in short windows."""
        compact = event.height < 740
        if self._compact_download == compact:
            return
        self._compact_download = compact
        tab = self.download_tab
        hero = tab.url_entry.master.master
        hero.master.pack_configure(pady=2 if compact else 12)
        hero.configure(padding=(16, 2 if compact else 12))
        hero.pack_configure(pady=(0, 2 if compact else 10))
        tab.stats_panel.master.configure(padding=(14, 2 if compact else 10))
        tab.pipeline_badge.pack_configure(pady=(0, 2 if compact else 8))
        tab.stats_panel.pack_configure(pady=(2 if compact else 8, 0))
        tab.btn_cancel.master.pack_configure(pady=(2 if compact else 10, 0))
        tab.stage_panels.set_compact(compact)

    def _setup_global_shortcuts(self):
        """Configura atalhos de teclado globais"""
        # Ctrl+A seleciona tudo em qualquer Entry
        self.root.bind_class(
            "TEntry", "<Control-a>",
            lambda e: (e.widget.select_range(0, "end"), e.widget.icursor("end"), "break"),
        )
        # Ctrl+L foca no campo URL da aba Download
        self.root.bind("<Control-l>", self._focus_url_entry)
        # Detectar troca de aba para clipboard inteligente
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

    def _focus_url_entry(self, event=None):
        """Foca no campo URL da aba Download"""
        self.select_tab("download")
        self.download_tab.url_entry.focus_set()
        return "break"

    def _on_tab_changed(self, event=None):
        """Ao trocar para a aba Download, verifica clipboard por URLs"""
        try:
            current = self.notebook.index(self.notebook.select())
        except Exception:
            return
        if current == 0:  # Download tab
            self.download_tab.check_clipboard_url()

    def select_tab(self, name):
        tab = self.tabs.get(name)
        if tab:
            self.notebook.select(tab)

    def _is_busy(self) -> bool:
        # A terminal snapshot can still have log lines waiting for the UI.
        return bool(self.active_job_id or getattr(self, "active_batch_id", None)) or has_active_work()

    def start_urls(self, urls):
        if self._is_busy():
            messagebox.showwarning("Aviso", "Ha um processamento em andamento.")
            return False
        if not urls:
            return False

        self.download_tab.set_processing(True)
        self.queue_tab.set_processing(True)
        self._log(f"📋 Enfileirando {len(urls)} item(ns) via app.queue…")

        batch_id = str(uuid.uuid4())
        created_ids = queue_add_items(
            list(urls),
            status="queued",
            batch_id=batch_id,
            batch_title=f"Download ({len(urls)} itens)",
            auto_start=True,
        )
        if not created_ids:
            self.download_tab.set_processing(False)
            self.queue_tab.set_processing(False)
            return False
        self._begin_batch_watch(batch_id, created_ids, origin="direct")
        return True

    def start_local_file(self, filepath):
        if self._is_busy():
            messagebox.showwarning("Aviso", "Ha um processamento em andamento.")
            return

        self.download_tab.set_processing(True)
        self.queue_tab.set_processing(True)
        self._log("📁 Enfileirando arquivo local via app.jobs…")

        jid = str(uuid.uuid4())
        create_job(
            path=filepath,
            job_id=jid,
            auto_start=True,
        )
        self.active_batch_id = None
        self._batch_job_ids = []
        self._begin_job_watch(jid)

    def start_queue_batch(self, job_ids=None, *, include_failed=True):
        if self._is_busy():
            messagebox.showwarning("Aviso", "Ha um processamento em andamento.")
            return False

        batch_id, promoted_ids = queue_process_queue(
            job_ids=job_ids,
            auto_start=True,
            include_failed=include_failed,
        )
        if not batch_id or not promoted_ids:
            messagebox.showwarning("Aviso", "A fila esta vazia.")
            return False

        self.download_tab.set_processing(True)
        self.queue_tab.set_processing(True)
        self._log(f"📋 Processando fila ({len(promoted_ids)} item(ns)) via app.queue…")
        self._begin_batch_watch(batch_id, promoted_ids, origin="queue")
        if hasattr(self, "queue_tab"):
            self.queue_tab.refresh()
        return True

    def start_queue_items(self, items):
        """Compatibility wrapper: enqueue/start items through app.queue (never writes to legacy `queue`)."""
        if self._is_busy():
            messagebox.showwarning("Aviso", "Ha um processamento em andamento.")
            return False
        if not items:
            return False

        # If items are already job_id strings or (job_id, url) tuples from app.queue, promote them
        urls = []
        for it in items:
            if isinstance(it, (tuple, list)) and len(it) >= 2:
                urls.append(str(it[1]))
            else:
                urls.append(str(it))
        return self.start_urls(urls)

    def _resume_watching_batch(self, batch_id: str):
        items = list_batch_items(batch_id)
        pending = [j for j in items if j.status in ("running", "queued") and j.paused_at is None]
        if not pending:
            return
        self.download_tab.set_processing(True)
        self.queue_tab.set_processing(True)
        self._begin_batch_watch(batch_id, [j.id for j in items], first_job_id=pending[0].id, origin="queue")

    def _begin_batch_watch(self, batch_id: str, job_ids, *, first_job_id=None, origin="queue"):
        self.active_batch_id = batch_id
        self._active_batch_origin = origin
        self._batch_job_ids = list(job_ids or [])
        self._batch_any_success = False
        target = first_job_id or (self._batch_job_ids[0] if self._batch_job_ids else None)
        if target:
            self._begin_job_watch(target)

    def cancel_process(self):
        if hasattr(self, "download_tab") and self.download_tab.cancel_pending_resolution():
            self._log("⚠️ Resolução de URL cancelada.")
        bid = getattr(self, "active_batch_id", None)
        if bid:
            origin = getattr(self, "_active_batch_origin", "queue")
            if origin == "direct":
                # Direct download ("Transcrever agora"): cancel terminates items as 'cancelled'
                # so they do NOT enter the Queue tab or run on next 'Processar Fila'.
                queue_cancel_batch(bid)
                self._log("⏳ Cancelando download direto…")
            else:
                _reverted_ids, running_id = queue_cancel_gui_batch(bid)
                if running_id:
                    revert_set = getattr(self, "_gui_cancel_revert_ids", None)
                    if revert_set is None:
                        self._gui_cancel_revert_ids = set()
                        revert_set = self._gui_cancel_revert_ids
                    revert_set.add(running_id)
                    self._schedule_gui_cancel_revert(delay_ms=50)
                if hasattr(self, "queue_tab"):
                    try:
                        self.queue_tab.refresh()
                    except Exception:
                        pass
                self._log("⏳ Cancelando lote…")
        elif self.active_job_id:
            cancel_job(self.active_job_id)
            self._log("⏳ Cancelando job…")

    def _schedule_gui_cancel_revert(self, delay_ms=150):
        closing = getattr(self, "_closing", None)
        if closing is not None and closing.is_set():
            return
        if getattr(self, "_cancel_revert_after_id", None) is not None:
            return
        try:
            self._cancel_revert_after_id = self.root.after(delay_ms, self._drain_gui_cancel_reverts)
        except Exception:
            self._cancel_revert_after_id = None

    def _drain_gui_cancel_reverts(self):
        """Independently revert any queue-cancel running item once it reaches 'cancelled'.

        Does NOT depend on active_job_id tracking that item. Retries on SQLite busy/locked
        without freezing the UI, and preserves 'done'/'failed' if the item finished before cancel took effect.
        """
        self._cancel_revert_after_id = None
        closing = getattr(self, "_closing", None)
        if closing is not None and closing.is_set():
            return
        revert_set = getattr(self, "_gui_cancel_revert_ids", None)
        if not revert_set:
            return
        any_reverted = False
        needs_retry = False
        for jid in list(revert_set):
            try:
                j = get_job(jid)
            except sqlite3.OperationalError:
                needs_retry = True
                continue
            if j is None or j.status in ("done", "failed", "draft"):
                # Preserve done/failed if finished before cancel took effect
                revert_set.discard(jid)
                continue
            if j.status == "cancelled":
                try:
                    if revert_cancelled_job_to_draft(jid, busy_timeout_ms=200):
                        any_reverted = True
                    revert_set.discard(jid)
                except sqlite3.OperationalError:
                    needs_retry = True
                continue
            # Still running/queued while stopping: keep watching
            needs_retry = True

        if any_reverted and hasattr(self, "queue_tab"):
            try:
                self.queue_tab.refresh()
            except Exception:
                pass
        if needs_retry and revert_set:
            self._schedule_gui_cancel_revert(delay_ms=150)

    def _begin_job_watch(self, job_id: str):
        self.active_job_id = job_id
        self._log_reader = JobLogReader()
        self._batch_accumulated_mb = 0.0
        self._current_item_download_mb = 0.0
        self._modern_stats = False
        self._last_speed_sample = None
        self._stats_item = None
        self._last_reset_token = None
        self._terminal = False
        self._stop_cpu_monitor()
        if hasattr(self.download_tab, "stats_panel"):
            panel = self.download_tab.stats_panel
            panel.update_files(0, None)
            panel.update_gpu()
            panel.update_network("Inativa")
            self._cpu_monitor = CpuMonitor()
            self._cpu_monitor.start()
        if self._poll_after_id is not None:
            try:
                self.root.after_cancel(self._poll_after_id)
            except Exception:
                pass
        self._poll_job()
        self._ensure_confirm_pump()

    def _stop_cpu_monitor(self):
        if getattr(self, "_cpu_monitor", None):
            self._cpu_monitor.stop()
            self._cpu_monitor = None

    def _refresh_general_stats(self, job=None):
        """Only render snapshots. No filesystem or process queries on Tk."""
        stages = (job.progress or {}).get("by_stage", {}) if job else {}
        stats = stages.get("stats", {})
        tr = stages.get("transcription", {})
        if tr.get("item_index") != stats.get("item_index"):
            tr = {}
        fresh = (not self._terminal and not stats.get("item_finished")
                 and 0 <= time.monotonic() - tr.get("sample_at", 0) <= 2)
        system, app = self._cpu_monitor.latest if self._cpu_monitor else (None, None)
        panel = self.download_tab.stats_panel
        panel.update_threads(tr.get("threads"), tr.get("effective_threads"),
                             tr.get("observed_threads") if fresh else None)
        panel.update_cpu(system, app, tr.get("whisper_cpu_percent") if fresh else None)

        gpu_at = tr.get("gpu_sample_at")
        gpu_live = (not self._terminal and not stats.get("item_finished")
                    and gpu_at is not None and 0 <= time.monotonic() - gpu_at <= 3)
        panel.update_gpu(tr.get("backend"), tr.get("gpu_percent") if gpu_live else None,
                         tr.get("gpu_memory_mib") if gpu_live else None)

    def _download_speed(self, message):
        speed = message.get("speed")
        if (self._terminal or not self._transfer_active or not speed
                or speed in ("-", "N/A", "N/D") or message.get("percent", 0) >= 100):
            return "-"
        now = time.monotonic()
        when = message.get("sample_at")
        if when is None:  # Legacy producers have no monotonic timestamp.
            if self._last_speed_sample != message:
                self._last_speed_sample = dict(message)
                self._speed_seen_at = now
            when = self._speed_seen_at
        if not 0 <= now - when <= 2:
            return "-"
        return "N/D" if "unknown" in speed.lower() else speed

    def _poll_job(self):
        """Poll app.jobs for log/progress and completion (UI thread)."""
        jid = self.active_job_id
        closing = getattr(self, "_closing", None)
        if not jid or (closing is not None and closing.is_set()):
            return

        try:
            job = get_job(jid)
        except sqlite3.OperationalError:
            self._poll_after_id = self.root.after(200, self._poll_job)
            return

        if not job:
            self._finish_processing()
            return

        delta = self._log_reader.read(job)
        if delta.stale:
            self._poll_after_id = self.root.after(50, self._poll_job)
            return
        if delta.lost:
            self.download_tab.log_message(
                "⚠️ Parte do log foi perdida antes da leitura (limite de 12.000 caracteres).",
                "warning",
            )
        self._drain_job_log(job, delta.lines)

    def _drain_job_log(self, job, lines, offset=0):
        """Paint a bounded batch per Tk turn, including the terminal snapshot."""
        if self.active_job_id != job.id:
            return
        stop = offset + 50
        for line in lines[offset:stop]:
            if line.strip():
                self.download_tab.log_message(line, "info")
        if stop < len(lines):
            self._poll_after_id = self.root.after(1, self._drain_job_log, job, lines, stop)
            return

        self._terminal = job.status in ("done", "failed", "cancelled")
        if job.progress:
            self._apply_progress_state(job.progress)

        # Always refresh general stats while job is active
        if job.status in ("queued", "running"):
            self._refresh_general_stats(job)
            self._drain_stalled_ui()
            self._refresh_stalled_async()

        if job.status in ("done", "failed", "cancelled", "draft") and not job.log_pending:
            if job.status == "failed" and job.error_message:
                self.download_tab.log_message(f"❌ {job.error_message}", "error")
            elif job.status == "cancelled":
                self.download_tab.log_message("⚠️ Job cancelado", "warning")
            elif job.status == "done":
                self._batch_any_success = True
                self.download_tab.log_message("✅ Job concluído", "success")
            if hasattr(self, "queue_tab"):
                disp = "Ignorado" if (job.status == "done" and job.outcome == "skipped_duplicate") else job.status
                self.queue_tab.update_status(job.id, disp)
            # Final stats snapshot before advancing or clearing
            self._refresh_general_stats(job)

            next_jid = self._find_next_batch_job_id(exclude_id=job.id)
            if next_jid is not None:
                # Advance smoothly to the next item of the same batch without releasing buttons or resetting cumulative stats
                self.active_job_id = next_jid
                self._log_reader = JobLogReader()
                self._terminal = False
                self._stats_item = None
                self._last_reset_token = None
                self._poll_after_id = self.root.after(100, self._poll_job)
                return

            overall_ok = (job.status == "done") or bool(getattr(self, "_batch_any_success", False))
            self._finish_processing(success=overall_ok)
            return

        self._poll_after_id = self.root.after(200, self._poll_job)

    def _find_next_batch_job_id(self, *, exclude_id=None):
        bid = getattr(self, "active_batch_id", None)
        if not bid:
            return None
        try:
            items = list_batch_items(bid)
        except sqlite3.OperationalError:
            return None
        for it in items:
            if it.id == exclude_id:
                continue
            if it.status in ("running", "queued") and it.paused_at is None:
                return it.id
        return None

    def _finish_processing(self, success=True):
        self._stop_cpu_monitor()
        if hasattr(self, "download_tab") and hasattr(self.download_tab, "stage_panels"):
            if hasattr(self.download_tab.stage_panels, "stop_all_animations"):
                self.download_tab.stage_panels.stop_all_animations()
        self.active_job_id = None
        self.active_batch_id = None
        self._active_batch_origin = None
        self._batch_job_ids = []
        self._poll_after_id = None
        if getattr(self, "_gui_cancel_revert_ids", None):
            self._drain_gui_cancel_reverts()
        if hasattr(self, "queue_tab"):
            try:
                self.queue_tab.refresh()
            except Exception:
                pass
        self._on_complete(success=success)

    def _on_escape(self, event):
        """Cancela processamento ao pressionar Escape (se não estiver em campo de texto)"""
        focused_widget = self.root.focus_get()
        if isinstance(focused_widget, (tk.Entry, tk.Text)):
            return

        if self.active_job_id:
            job = get_job(self.active_job_id)
            if job and job.status in ("queued", "running"):
                self.cancel_process()

    def _log(self, message):
        closing = getattr(self, "_closing", None)
        if closing is not None and closing.is_set():
            return
        try:
            self.root.after(0, lambda: self.download_tab.log_message(str(message), "info"))
        except tk.TclError:
            pass

    def _apply_progress_state(self, progress: dict):
        """Apply merged job progress (by_stage) or a single flat event."""
        if not isinstance(progress, dict):
            return
        by_stage = progress.get("by_stage")
        stages = by_stage or {progress.get("stage"): progress}
        stats = stages.get("stats", {})
        if "downloaded_bytes" in stats:
            self._modern_stats = True
            item = stats.get("item_index")
            if item != getattr(self, "_stats_item", None):
                self.download_tab.stage_panels.reset()
                self._stats_item = item
            by_stage = {
                key: value for key, value in stages.items()
                if key not in ("download", "conversion", "transcription", "pipeline_mode")
                or value.get("item_index") in (None, stats.get("item_index"))
            }
        self._transfer_active = stats.get(
            "download_active", "conversion" not in stages and "transcription" not in stages
        )
        if "download" not in (by_stage or stages) and hasattr(self.download_tab, "stats_panel"):
            self.download_tab.stats_panel.update_network("Inativa")
        if isinstance(by_stage, dict) and by_stage:
            # Stable order so later stages paint after earlier ones
            order = (
                "pipeline_mode",
                "download",
                "conversion",
                "transcription",
                "stats",
                "nerd_download",
                "nerd_conversion",
                "nerd_transcription",
                "nerd_filesystem",
                "status",
            )
            seen = set()
            for key in order:
                if key in by_stage:
                    self._apply_progress_dict(by_stage[key])
                    seen.add(key)
            for key, payload in by_stage.items():
                if key not in seen and isinstance(payload, dict):
                    self._apply_progress_dict(payload)
            return
        # Flat single-event format (legacy)
        self._apply_progress_dict(progress)

    def _apply_progress_dict(self, message: dict):
        if not isinstance(message, dict):
            return
        stage = message.get("stage")

        if stage == "pipeline_mode":
            mode = message.get("mode", "idle")
            visible_stages = message.get("visible_stages")
            reset_token = message.get("reset_token")
            if (
                reset_token is not None
                and reset_token != getattr(self, "_last_reset_token", None)
                and hasattr(self.download_tab, "stage_panels")
            ):
                self._last_reset_token = reset_token
                self.download_tab.stage_panels.reset(preserve_visible=True)
            # Avoid spam: only set when mode changes, but always sync visible stages
            if getattr(self.download_tab, "current_mode", None) != mode:
                self.download_tab.set_pipeline_mode(mode, visible_stages=visible_stages)
            elif visible_stages is not None and hasattr(self.download_tab, "set_visible_stages"):
                self.download_tab.set_visible_stages(visible_stages)
        elif stage == "download":
            downloaded = message.get("downloaded_mb", 0) or 0
            total = message.get("total_mb", 0) or 0
            if not self._modern_stats:
                # Compatibility only. New jobs publish absolute totals, even
                # when zero or unavailable. Never add the conversion size.
                sample = float(downloaded)
                if sample < self._current_item_download_mb:
                    self._batch_accumulated_mb += self._current_item_download_mb
                self._current_item_download_mb = sample
                amount = round((self._batch_accumulated_mb + sample) * 1024**2)
                self.download_tab.stats_panel.update_files(amount, None)
            speed = self._download_speed(message)
            self.download_tab.stats_panel.update_network("Inativa" if speed == "-" else speed)
            if getattr(self.download_tab, "current_mode", None) == "streaming":
                downloaded = None
            is_indeterminate = bool(message.get("indeterminate", False)) and not self._terminal
            self.download_tab.update_download_progress(
                percent=int(message.get("percent", 0) or 0),
                speed=speed,
                eta=message.get("eta", "-") if speed != "-" else "-",
                downloaded=downloaded,
                total=total,
                indeterminate=is_indeterminate,
                track_percent=message.get("track_percent"),
                failed=bool(message.get("failed", False)),
            )
        elif stage == "conversion":
            if message.get("waiting") and hasattr(self.download_tab, "stage_panels") and hasattr(
                self.download_tab.stage_panels, "reset_conversion"
            ):
                self.download_tab.stage_panels.reset_conversion()
            else:
                size = message.get("size_mb", 0) or 0
                is_indeterminate = bool(message.get("indeterminate", False)) and not self._terminal
                self.download_tab.update_conversion_progress(
                    percent=int(message.get("percent", 0) or 0),
                    format_info=message.get("format", "PCM 16kHz Mono"),
                    speed=message.get("speed", "-"),
                    size=size,
                    indeterminate=is_indeterminate,
                    message=message.get("message"),
                    failed=bool(message.get("failed", False)),
                )
        elif stage == "transcription":
            threads = message.get("threads")
            if threads == 0:
                threads = f"Auto → {message.get('effective_threads') or 'N/D'}"
            is_indeterminate = bool(message.get("indeterminate", False)) and not self._terminal
            self.download_tab.update_transcription_progress(
                percent=int(message.get("percent", 0) or 0),
                elapsed=message.get("elapsed", "00:00"),
                model=message.get("model", ""),
                threads=threads or "N/D",
                words=message.get("words", 0) or 0,
                indeterminate=is_indeterminate,
                message=message.get("message"),
                failed=bool(message.get("failed", False)),
            )
        elif stage == "stats":
            self.download_tab.update_stats(**message)
        elif stage == "nerd_download":
            self.download_tab.update_nerd_download(**message)
        elif stage == "nerd_conversion":
            self.download_tab.update_nerd_conversion(**message)
        elif stage == "nerd_transcription":
            self.download_tab.update_nerd_transcription(**message)
        elif stage == "nerd_filesystem":
            self.download_tab.update_nerd_filesystem(**message)
        elif stage == "status":
            # status is also mirrored in log via append_log; skip duplicate UI spam
            pass

    def _update_progress(self, message):
        """Legacy callback shape — kept for compatibility if needed."""
        def apply_update():
            if isinstance(message, dict):
                self._apply_progress_state(message)
            else:
                self.download_tab.update_progress(message)

        self.root.after(0, apply_update)

    def _refresh_stalled_async(self, *, force: bool = False):
        """Check stalled live executors in a background thread (never query DB on Tk thread)."""
        if not hasattr(self, "_stalled_lock"):
            return
        closing = getattr(self, "_closing", None)
        if closing is not None and closing.is_set():
            return
        now = time.monotonic()
        with self._stalled_lock:
            if self._stalled_check_inflight:
                return
            if not force and (now - self._stalled_last_check) < 5.0:
                return
            self._stalled_check_inflight = True
            self._stalled_last_check = now

        def _bg():
            found = None
            try:
                items = list_stalled_jobs()
                if items:
                    found = dict(items[0])
            except Exception:
                found = None
            finally:
                with self._stalled_lock:
                    self._stalled_job = found
                    self._stalled_check_inflight = False
                self._stalled_dirty.set()

        threading.Thread(target=_bg, name="gui-stalled-check", daemon=True).start()

    def _drain_stalled_ui(self):
        """Apply pending stalled-job updates on the Tk main thread (zero cross-thread Tk calls)."""
        dirty = getattr(self, "_stalled_dirty", None)
        if dirty is None or not dirty.is_set():
            return
        dirty.clear()
        with self._stalled_lock:
            notice = self._stalled_term_notice
            self._stalled_term_notice = None
        if notice is not None:
            self._log(notice)
        self._apply_stalled_banner()

    def _apply_stalled_banner(self):
        """Render the latest stalled-job snapshot on Tk (no DB or process queries)."""
        closing = getattr(self, "_closing", None)
        if closing is not None and closing.is_set():
            return
        if not hasattr(self, "_stalled_banner"):
            return
        with self._stalled_lock:
            stalled = dict(self._stalled_job) if isinstance(self._stalled_job, dict) else None
        if stalled is not None:
            msg = str(stalled.get("message") or "sem resposta")
            self._stalled_label.config(text=f"⚠️ Trabalho em execução ({msg})")
            self._stalled_terminate_btn.config(state=tk.NORMAL)
            if not self._stalled_banner_visible:
                self._stalled_banner.pack(
                    before=self.notebook, fill=tk.X, padx=10, pady=(6, 0)
                )
                self._stalled_banner_visible = True
        else:
            if self._stalled_banner_visible:
                self._stalled_banner.pack_forget()
                self._stalled_banner_visible = False

    def _on_terminate_stalled_clicked(self):
        """Confirm with user and force-terminate stalled executor in a background thread."""
        with self._stalled_lock:
            stalled = dict(self._stalled_job) if isinstance(self._stalled_job, dict) else None
        if stalled is None:
            self._apply_stalled_banner()
            return
        jid = stalled.get("id")
        msg = str(stalled.get("message") or "sem resposta")
        confirmed = messagebox.askyesno(
            "Encerrar trabalho sem resposta",
            f"O trabalho em execução está {msg}.\nDeseja encerrar o executor travado?",
        )
        if not confirmed:
            return
        self._stalled_terminate_btn.config(state=tk.DISABLED)

        def _bg_term():
            ok = False
            try:
                ok = bool(terminate_stalled_job(str(jid), timeout=10.0))
            except Exception:
                ok = False
            with self._stalled_lock:
                if ok and isinstance(self._stalled_job, dict) and self._stalled_job.get("id") == jid:
                    self._stalled_job = None
                if ok:
                    self._stalled_term_notice = f"⚠️ Trabalho sem resposta encerrado manualmente ({str(jid)[:8]})."
                else:
                    self._stalled_term_notice = f"❌ Não foi possível confirmar o encerramento do trabalho ({str(jid)[:8]})."
            self._stalled_dirty.set()

        threading.Thread(target=_bg_term, name="gui-stalled-terminate", daemon=True).start()

    def _handle_interaction_request(self, req: InteractionRequest):
        """Process-wide non-blocking interaction handler (invoked on worker thread; never touches Tk)."""
        if self._closing.is_set():
            return
        self._interaction_queue.put(req)
        self._interaction_pending.set()

    def _ensure_idle_interaction_check(self):
        """Low-frequency (300 ms) idle watcher that activates the fast pump only when a request arrives."""
        if self._closing.is_set():
            return
        if self._idle_interaction_id is None and self._confirm_pump_id is None:
            self._idle_interaction_id = self.root.after(300, self._idle_interaction_check)

    def _idle_interaction_check(self):
        self._idle_interaction_id = None
        if self._closing.is_set():
            return
        self._drain_stalled_ui()
        has_interaction = self._interaction_pending.is_set() or (
            hasattr(self, "_interaction_queue") and not self._interaction_queue.empty()
        )
        if self.active_job_id or has_interaction or not self._confirm_queue.empty():
            self._pump_confirms()
            return
        self._refresh_stalled_async()
        self._idle_interaction_id = self.root.after(300, self._idle_interaction_check)

    def _ensure_confirm_pump(self):
        if not hasattr(self, "_confirm_queue"):
            return
        if self._closing.is_set():
            return
        if self._idle_interaction_id is not None:
            try:
                self.root.after_cancel(self._idle_interaction_id)
            except Exception:
                pass
            self._idle_interaction_id = None
        if self._confirm_pump_id is None:
            self._confirm_pump_id = self.root.after(50, self._pump_confirms)

    def _pump_confirms(self):
        self._confirm_pump_id = None
        if self._closing.is_set():
            return
        while True:
            try:
                title, message, result, done = self._confirm_queue.get_nowait()
            except queue.Empty:
                break
            if self._closing.is_set():
                done.set()
                continue
            try:
                result["value"] = messagebox.askyesno(title, message)
            except Exception:
                result["value"] = False
            finally:
                done.set()
        if hasattr(self, "_interaction_queue"):
            # Clear pending signal BEFORE draining so any concurrent put()+set() stays visible.
            self._interaction_pending.clear()
            while True:
                try:
                    req = self._interaction_queue.get_nowait()
                except queue.Empty:
                    break
                if self._closing.is_set():
                    continue
                try:
                    accepted = bool(messagebox.askyesno(req.title or "Confirmação", req.message))
                except Exception:
                    accepted = False
                if "reprocess" in req.options:
                    chosen = "reprocess" if accepted else "skip"
                elif "accept" in req.options:
                    chosen = "accept" if accepted else "decline"
                else:
                    chosen = req.options[0] if (accepted and req.options) else req.default_option
                answer_interaction(req.id, chosen)
        if self._closing.is_set():
            return
        has_interaction = self._interaction_pending.is_set() or (
            hasattr(self, "_interaction_queue") and not self._interaction_queue.empty()
        )
        if self.active_job_id or has_interaction or not self._confirm_queue.empty():
            self._confirm_pump_id = self.root.after(50, self._pump_confirms)
        else:
            self._ensure_idle_interaction_check()

    def _confirm_action(self, title, message):
        if self._closing.is_set():
            return False
        result = {"value": False}
        done = threading.Event()
        with self._confirm_lock:
            if self._closing.is_set():
                return False
            self._pending_confirms.add(done)

        self._confirm_queue.put((title, message, result, done))

        try:
            done.wait(timeout=600)
        finally:
            with self._confirm_lock:
                self._pending_confirms.discard(done)
        return False if self._closing.is_set() else result["value"]

    def _on_complete(self, success=True):
        closing = getattr(self, "_closing", None)
        if closing is not None and closing.is_set():
            return

        def apply_complete():
            if closing is not None and closing.is_set():
                return
            self.download_tab.finish_progress(success=success)
            self.download_tab.set_processing(False)
            self.queue_tab.set_processing(False)
            self.history_tab.refresh()
            self.library_tab.refresh()

        try:
            self.root.after(0, apply_complete)
        except tk.TclError:
            pass

    def _import_list(self):
        filepath = filedialog.askopenfilename(
            filetypes=[("Arquivo de Texto", ("*.txt", "*.TXT")), ("Todos", "*")]
        )

        if not filepath:
            return

        try:
            with open(filepath, "r", encoding="utf-8") as handle:
                urls = [
                    line.strip()
                    for line in handle.readlines()
                    if line.strip() and not line.strip().startswith("#")
                ]

            self.select_tab("queue")
            if not urls:
                messagebox.showinfo("Sucesso", "0 URLs importadas.")
                return
            self.queue_tab.import_urls_async(urls)
        except Exception as exc:
            messagebox.showerror("Erro", f"Erro ao importar: {exc}")

    def _open_output_dir(self):
        output_dir_setting = get_setting("output_dir")
        if output_dir_setting is None:
            messagebox.showwarning("Aviso", "Pasta nao existe.")
            return

        output_dir = str(output_dir_setting)
        if os.path.exists(output_dir):
            if sys.platform == "win32":
                os.startfile(output_dir)
            elif sys.platform == "darwin":
                subprocess.run(["open", output_dir])
            else:
                subprocess.run(["xdg-open", output_dir])
        else:
            messagebox.showwarning("Aviso", "Pasta nao existe.")

    def _show_about(self):
        messagebox.showinfo(
            "Sobre",
            "YouTube Transcriber\n\n"
            "Versao 2.2 (app layer)\n\n"
            "GUI, CLI e API compartilham app.jobs\n"
            "para download e transcricoes.",
        )

    def _begin_shutdown(self):
        self._closing.set()
        unregister_interaction_handler(self._handle_interaction_request)
        shutdown_interactions()
        self._stop_cpu_monitor()
        if hasattr(self, "input_resolver") and self.input_resolver is not None:
            self.input_resolver.cancel_all()
        if hasattr(self, "download_tab"):
            self.download_tab.cancel_pending_resolution()
            if hasattr(self.download_tab, "stage_panels") and hasattr(
                self.download_tab.stage_panels, "stop_all_animations"
            ):
                self.download_tab.stage_panels.stop_all_animations()
        if hasattr(self, "queue_tab"):
            self.queue_tab.cancel_pending_resolutions()
        if self._poll_after_id is not None:
            try:
                self.root.after_cancel(self._poll_after_id)
            except Exception:
                pass
            self._poll_after_id = None
        if getattr(self, "_cancel_revert_after_id", None) is not None:
            try:
                self.root.after_cancel(self._cancel_revert_after_id)
            except Exception:
                pass
            self._cancel_revert_after_id = None
        if getattr(self, "_confirm_pump_id", None) is not None:
            try:
                self.root.after_cancel(self._confirm_pump_id)
            except Exception:
                pass
            self._confirm_pump_id = None
        if getattr(self, "_idle_interaction_id", None) is not None:
            try:
                self.root.after_cancel(self._idle_interaction_id)
            except Exception:
                pass
            self._idle_interaction_id = None
        with self._confirm_lock:
            pending = list(self._pending_confirms)
        for ev in pending:
            ev.set()

    def _on_close(self):
        busy = False
        if self.active_job_id:
            try:
                job = get_job(self.active_job_id)
                busy = bool(job and job.status in ("queued", "running"))
            except sqlite3.OperationalError:
                busy = True
        if not busy:
            try:
                busy = has_active_work()
            except sqlite3.OperationalError:
                busy = False

        if busy:
            if messagebox.askyesno(
                "Confirmar",
                "Ha um processamento em andamento.\nDeseja realmente sair?",
            ):
                exit_deadline = time.monotonic() + 9.5
                jid = self.active_job_id
                bid = getattr(self, "active_batch_id", None)
                # Capture all in-flight (running/queued) items of this batch BEFORE cancelling
                # so items already cancelled earlier by the user stay cancelled, while any item
                # interrupted by THIS exit (even if active_job_id lagged behind) returns to draft.
                in_flight_ids = []
                if bid:
                    try:
                        in_flight_ids = get_batch_in_flight_ids(bid, busy_timeout_ms=250)
                    except Exception:
                        in_flight_ids = [jid] if jid else []
                elif jid:
                    in_flight_ids = [jid]
                pending_reverts = list(getattr(self, "_gui_cancel_revert_ids", ()) or ())
                if pending_reverts:
                    for rid in pending_reverts:
                        if rid not in in_flight_ids:
                            in_flight_ids.append(rid)
                # Cancel in memory (and DB if available) BEFORE waking any pending confirm dialogs
                request_exit_cancel(jid, busy_timeout_ms=300)
                self._begin_shutdown()
                rem_shutdown = max(0.5, min(8.2, exit_deadline - time.monotonic() - 0.6))
                shutdown_worker_for_exit(jid, timeout=rem_shutdown)
                if bid:
                    rem_ms = int(max(100, min(500, (exit_deadline - time.monotonic()) * 1000)))
                    try:
                        revert_batch_to_draft(
                            bid,
                            interrupted_job_id=jid,
                            interrupted_job_ids=in_flight_ids,
                            busy_timeout_ms=rem_ms,
                        )
                    except Exception:
                        pass
                # Also finalize any pending queue-cancel reverts if user cancelled then closed immediately
                for rid in pending_reverts:
                    rem_ms = int(max(50, min(300, (exit_deadline - time.monotonic()) * 1000)))
                    try:
                        revert_cancelled_job_to_draft(rid, busy_timeout_ms=rem_ms)
                    except Exception:
                        pass
                self.root.destroy()
        else:
            pending_reverts = list(getattr(self, "_gui_cancel_revert_ids", ()) or ())
            request_exit_cancel(None, busy_timeout_ms=200)
            self._begin_shutdown()
            shutdown_worker_for_exit(None, timeout=2.0)
            for rid in pending_reverts:
                try:
                    revert_cancelled_job_to_draft(rid, busy_timeout_ms=200)
                except Exception:
                    pass
            self.root.destroy()


# Must match StartupWMClass / Icon desktop id so GNOME/KDE map the open
# window to the launcher (otherwise dock shows generic gear + name "Tk").
APP_ID = "youtube-transcriber"
APP_TITLE = "YouTube Transcriber"


def _show_startup_error_dialog(title: str, message: str) -> None:
    try:
        err_root = tk.Tk()
        err_root.withdraw()
        messagebox.showerror(title, message)
        err_root.destroy()
    except Exception:
        print(f"Erro: {message}", file=sys.stderr)


def run():
    from config import Config, DataMigrationRequiredError
    from database import MigrationBlockedError, SchemaReadOnlyError, ensure_database_ready

    # Validate data directory and database readiness before constructing the main window so
    # legacy data, blocked migrations, or read-only future schemas show a clear dialog/message
    # without traceback and without touching old files.
    try:
        Config()
        ensure_database_ready()
    except DataMigrationRequiredError as exc:
        _show_startup_error_dialog("Preparação de dados necessária", str(exc))
        raise SystemExit(2)
    except MigrationBlockedError as exc:
        _show_startup_error_dialog("Migração do banco bloqueada", str(exc))
        raise SystemExit(2)
    except SchemaReadOnlyError as exc:
        _show_startup_error_dialog("Banco em modo somente leitura", str(exc))
        raise SystemExit(2)

    # className/baseName set WM_CLASS on X11/XWayland (instance, class).
    # Without this, Tk defaults to ("tk", "Tk") and the shell ignores the .desktop.
    root = tk.Tk(className=APP_ID, baseName=APP_ID)
    try:
        root.tk.call("tk", "appname", APP_ID)
    except tk.TclError:
        pass
    root.title(APP_TITLE)
    try:
        app = YouTubeTranscriberApp(root)
    except (DataMigrationRequiredError, MigrationBlockedError, SchemaReadOnlyError) as exc:
        try:
            root.withdraw()
            messagebox.showerror("Erro ao iniciar o banco de dados", str(exc))
            root.destroy()
        except Exception:
            print(f"Erro: {exc}", file=sys.stderr)
        raise SystemExit(2)
    root.mainloop()

if __name__ == "__main__":
    run()
