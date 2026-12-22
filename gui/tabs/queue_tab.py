import queue
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from datetime import datetime

from app.queue import (
    add_item as queue_add_item,
    add_items as queue_add_items,
    clear_queue as queue_clear,
    count_clearable as queue_count_clearable,
    list_gui_queue_items as queue_list_gui_items,
    remove_item as queue_remove_item,
    replace_expanded_item as queue_replace_expanded_item,
)
from gui.widgets.context_menu import attach_entry_context_menu, attach_treeview_context_menu
from gui.widgets.tooltip import ToolTip
from gui.widgets.treeview_style import apply_treeview_row_style


_QUEUE_VISIBLE_STATUSES = ("draft", "queued", "running", "failed")


def _display_status(job) -> str:
    if getattr(job, "paused_at", None) is not None and job.status in ("draft", "queued"):
        return "paused"
    if job.status == "done" and getattr(job, "outcome", None) == "skipped_duplicate":
        return "Ignorado"
    return str(job.status or "draft")


class QueueTab(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self._active_resolution_ids = set()
        self._pending_tree_rows = []
        self._removed_queue_ids = set()
        self._tree_drain_after_id = None
        self._resolution_ui_queue = queue.SimpleQueue()
        self._resolution_pump_id = None
        self._process_resolution_id = None
        self._create_widgets()
        self.refresh()

    def _create_widgets(self):
        input_frame = ttk.Frame(self)
        input_frame.pack(fill=tk.X, padx=10, pady=10)

        ttk.Label(input_frame, text="Adicionar URL:").pack(side=tk.LEFT)

        self.queue_entry = ttk.Entry(input_frame, font=("Segoe UI", 10))
        self.queue_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=10)
        self.queue_entry.bind("<Return>", lambda e: self._add_to_queue())
        self.queue_entry.bind("<Escape>", lambda e: self.queue_entry.delete(0, tk.END))
        attach_entry_context_menu(self.queue_entry)

        btn_add = ttk.Button(
            input_frame,
            text="Adicionar",
            command=self._add_to_queue,
        )
        btn_add.pack(side=tk.RIGHT)
        ToolTip(btn_add, "Adicionar URL a fila (Enter)")

        list_frame = ttk.LabelFrame(self, text="URLs na Fila", padding=10)
        list_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 5))

        tree_scroll = ttk.Scrollbar(list_frame)
        tree_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        apply_treeview_row_style(self.app.style)
        self.queue_tree = ttk.Treeview(
            list_frame,
            columns=("url", "status", "data"),
            show="headings",
            yscrollcommand=tree_scroll.set,
        )
        self.queue_tree.heading("url", text="URL")
        self.queue_tree.heading("status", text="Status")
        self.queue_tree.heading("data", text="Adicionado")
        self.queue_tree.column("url", width=420)
        self.queue_tree.column("status", width=90)
        self.queue_tree.column("data", width=120)
        self.queue_tree.pack(fill=tk.BOTH, expand=True)

        tree_scroll.config(command=self.queue_tree.yview)

        attach_treeview_context_menu(self.queue_tree, [
            ("📄 Copiar URL", self._copy_selected_url),
            None,
            ("🗑️ Remover", self._remove_from_queue),
        ])

        btn_frame = ttk.Frame(self)
        btn_frame.pack(fill=tk.X, padx=10, pady=(5, 10))

        btn_remove = ttk.Button(
            btn_frame,
            text="Remover Selecionado",
            command=self._remove_from_queue,
        )
        btn_remove.pack(side=tk.LEFT, padx=(0, 5))
        ToolTip(btn_remove, "Remover itens selecionados da fila")

        btn_clear = ttk.Button(
            btn_frame,
            text="Limpar Fila",
            command=self._clear_queue,
        )
        btn_clear.pack(side=tk.LEFT)
        ToolTip(btn_clear, "Remover todos os itens pendentes da fila")

        btn_import = ttk.Button(
            btn_frame,
            text="Importar Lista",
            command=self._import_list,
        )
        btn_import.pack(side=tk.LEFT, padx=(5, 0))
        ToolTip(btn_import, "Importar URLs de um arquivo .txt")

        self.btn_process_queue = ttk.Button(
            btn_frame,
            text="Processar Fila",
            command=self._process_queue,
        )
        self.btn_process_queue.pack(side=tk.RIGHT)
        ToolTip(self.btn_process_queue, "Processar todos os itens pendentes da fila")

    def set_processing(self, processing):
        if processing:
            self.btn_process_queue.config(state=tk.DISABLED)
        else:
            self.btn_process_queue.config(state=tk.NORMAL)

    def add_url(self, url):
        if not url:
            return
        from core.url_resolver import (
            canonicalize_watch_url,
            classify_youtube_url,
            is_youtube_url,
        )

        raw = str(url).strip()
        if not raw:
            return

        if is_youtube_url(raw):
            kind = classify_youtube_url(raw)
            if kind == "playlist":
                self._resolve_and_enqueue_async([raw], notify_playlist=True)
                return
            canonical = canonicalize_watch_url(raw)
            job_id = queue_add_item(canonical, input_type="url", status="draft")
            self._insert_queue_row(job_id, canonical, "draft", datetime.now())
            return

        # External HTTP(S) and local entries go straight to the queue without blocking on network;
        # external playlists are expanded in the background when "Processar Fila" is clicked.
        job_id = queue_add_item(raw, status="draft")
        self._insert_queue_row(job_id, raw, "draft", datetime.now())

    def import_urls_async(self, urls, *, notify_summary=True, on_finished=None):
        """Resolve and enqueue a list of URLs off the UI thread in batches."""
        cleaned = [str(u).strip() for u in (urls or []) if str(u).strip()]
        if not cleaned:
            if on_finished:
                on_finished(0)
            return None
        return self._resolve_and_enqueue_async(
            cleaned,
            notify_playlist=False,
            notify_summary=notify_summary,
            on_finished=on_finished,
        )

    def _resolve_and_enqueue_async(
        self,
        urls,
        *,
        notify_playlist=False,
        notify_summary=False,
        on_finished=None,
    ):
        inserted_total = {"count": 0}
        closing_ev = getattr(self.app, "_closing", None)

        def _on_batch(req_id, items):
            if closing_ev is not None and closing_ev.is_set():
                return
            if req_id not in self._active_resolution_ids:
                return
            batch_urls = [it.url for it in items if it.url]
            if not batch_urls:
                return
            created_ids = queue_add_items(batch_urls, status="draft")
            rows = list(zip(created_ids, batch_urls))
            inserted_total["count"] += len(rows)
            self._resolution_ui_queue.put(("batch", req_id, rows))

        def _on_done(result):
            if closing_ev is not None and closing_ev.is_set():
                return
            self._resolution_ui_queue.put(
                ("done", result, inserted_total["count"], notify_playlist, notify_summary, on_finished)
            )

        import uuid

        req_id = uuid.uuid4().hex
        self._active_resolution_ids.add(req_id)
        self._ensure_resolution_pump()
        handle = self.app.input_resolver.submit(
            list(urls),
            request_id=req_id,
            expand_watch_list=False,
            expand_external=False,
            fallback_on_error=True,
            batch_size=100,
            on_batch=_on_batch,
            on_done=_on_done,
        )
        return handle

    def _ensure_resolution_pump(self):
        closing_ev = getattr(self.app, "_closing", None)
        if self._resolution_pump_id is None and not (closing_ev is not None and closing_ev.is_set()):
            self._resolution_pump_id = self.after(15, self._pump_resolution_queue)

    def _pump_resolution_queue(self):
        self._resolution_pump_id = None
        closing_ev = getattr(self.app, "_closing", None)
        if closing_ev is not None and closing_ev.is_set():
            return
        while True:
            try:
                item = self._resolution_ui_queue.get_nowait()
            except queue.Empty:
                break
            kind = item[0]
            if kind == "batch":
                _, req_id, rows = item
                self._enqueue_tree_rows_if_active(req_id, rows)
            elif kind == "done":
                _, result, inserted_count, notify_pl, notify_sum, on_fin = item
                self._handle_queue_resolution_done(
                    result,
                    inserted_count=inserted_count,
                    notify_playlist=notify_pl,
                    notify_summary=notify_sum,
                    on_finished=on_fin,
                )
            elif kind == "process_expand_done":
                _, req_id, target_ids, failed_urls = item
                self._finish_process_after_expand(req_id, target_ids, failed_urls)
        if (self._active_resolution_ids or self._process_resolution_id) and not (
            closing_ev is not None and closing_ev.is_set()
        ):
            self._resolution_pump_id = self.after(15, self._pump_resolution_queue)

    def _enqueue_tree_rows_if_active(self, req_id, rows):
        if req_id not in self._active_resolution_ids:
            return
        now = datetime.now()
        self._queue_tree_rows([(jid, u, "draft", now) for jid, u in rows])

    def _handle_queue_resolution_done(
        self,
        result,
        *,
        inserted_count,
        notify_playlist,
        notify_summary,
        on_finished,
    ):
        if result.request_id not in self._active_resolution_ids:
            return
        self._active_resolution_ids.discard(result.request_id)

        if result.status == "cancelled":
            if on_finished:
                on_finished(inserted_count)
            return

        failed_count = getattr(result, "failed_count", 0) or 0
        if result.status in ("expired", "failed"):
            failed_count = max(1, failed_count)

        if notify_playlist:
            if failed_count > 0:
                messagebox.showwarning(
                    "Playlist",
                    f"{inserted_count} item(ns) adicionados a fila; "
                    f"{failed_count} falha(s) (link original mantido na fila).",
                )
            elif inserted_count == 0:
                messagebox.showwarning("Playlist", "Nao foi possivel expandir a playlist.")
            else:
                messagebox.showinfo(
                    "Playlist",
                    f"Playlist expandida: {inserted_count} video(s) adicionados a fila.",
                )
        elif notify_summary or failed_count > 0:
            if failed_count > 0:
                messagebox.showwarning(
                    "Importacao concluida com avisos",
                    f"{inserted_count} item(ns) entraram na fila; "
                    f"{failed_count} falha(s) (link original mantido na fila).",
                )
            else:
                messagebox.showinfo(
                    "Sucesso",
                    f"{inserted_count} item(ns) entraram na fila; 0 falhas.",
                )

        if on_finished:
            on_finished(inserted_count)

    def cancel_pending_resolutions(self):
        ids = list(self._active_resolution_ids)
        self._active_resolution_ids.clear()
        if self._process_resolution_id:
            ids.append(self._process_resolution_id)
            self._process_resolution_id = None
        for rid in ids:
            self.app.input_resolver.cancel(rid)
        self._pending_tree_rows.clear()
        if self._resolution_pump_id is not None:
            try:
                self.after_cancel(self._resolution_pump_id)
            except Exception:
                pass
            self._resolution_pump_id = None
        if self._tree_drain_after_id is not None:
            try:
                self.after_cancel(self._tree_drain_after_id)
            except Exception:
                pass
            self._tree_drain_after_id = None

    def _queue_tree_rows(self, rows, batch_size=50):
        self._pending_tree_rows.extend(rows)
        if self._tree_drain_after_id is None:
            self._drain_tree_rows(batch_size=batch_size)

    def _drain_tree_rows(self, batch_size=50):
        self._tree_drain_after_id = None
        if not self._pending_tree_rows:
            return
        chunk = self._pending_tree_rows[:batch_size]
        del self._pending_tree_rows[:batch_size]
        for job_id, url, status, added_at in chunk:
            jid_str = str(job_id)
            if jid_str in self._removed_queue_ids:
                continue
            if not self.queue_tree.exists(jid_str):
                self._insert_queue_row(jid_str, url, status, added_at)
        if self._pending_tree_rows:
            self._tree_drain_after_id = self.after(1, self._drain_tree_rows, batch_size)

    def _clear_pending_tree_rows(self):
        self._pending_tree_rows.clear()
        if self._tree_drain_after_id is not None:
            try:
                self.after_cancel(self._tree_drain_after_id)
            except Exception:
                pass
            self._tree_drain_after_id = None

    def _add_to_queue(self):
        url = self.queue_entry.get().strip()
        if not url:
            return
        self.add_url(url)
        self.queue_entry.delete(0, tk.END)

    def _copy_selected_url(self):
        """Copia a URL do item selecionado para o clipboard"""
        selected = self.queue_tree.selection()
        if selected:
            values = self.queue_tree.item(selected[0])["values"]
            if values:
                self.clipboard_clear()
                self.clipboard_append(str(values[0]))

    def _remove_from_queue(self):
        selected = self.queue_tree.selection()
        removed_ids = {str(item) for item in selected}
        if removed_ids:
            self._removed_queue_ids.update(removed_ids)
            if self._pending_tree_rows:
                self._pending_tree_rows = [
                    row for row in self._pending_tree_rows if str(row[0]) not in removed_ids
                ]
        for item in selected:
            if queue_remove_item(str(item)):
                if self.queue_tree.exists(item):
                    self.queue_tree.delete(item)

    def _clear_queue(self, *, confirm=True):
        clearable = queue_count_clearable()
        if confirm and clearable > 0:
            if not messagebox.askyesno(
                "Limpar Fila",
                f"Remover {clearable} item(ns) pendentes/pausados da fila?\n"
                "Itens em execução e histórico não serão afetados.",
            ):
                return
        self.cancel_pending_resolutions()
        self._clear_pending_tree_rows()
        self._removed_queue_ids.clear()
        queue_clear()
        self.refresh()

    def _process_queue(self):
        # F-08: process BOTH draft and failed items of the GUI queue (exact same items shown on screen).
        gui_items = queue_list_gui_items(limit=100000, offset=0)
        runnable = [j for j in gui_items if j.status in ("draft", "failed")]
        if not runnable:
            messagebox.showwarning("Aviso", "A fila esta vazia.")
            return

        from core.url_resolver import is_http_url, is_youtube_url

        external_drafts = [
            j for j in runnable
            if j.status == "draft"
            and j.input_type == "url"
            and is_http_url(j.input_value)
            and not is_youtube_url(j.input_value)
        ]
        if not external_drafts:
            self.app.start_queue_batch([j.id for j in runnable], include_failed=True)
            self.app.select_tab("download")
            return

        # Expand external playlists in background before promoting drafts/failed to a batch.
        import threading
        import uuid

        req_id = uuid.uuid4().hex
        self._process_resolution_id = req_id
        self.set_processing(True)
        self._ensure_resolution_pump()
        closing_ev = getattr(self.app, "_closing", None)
        draft_snapshot = [(j.id, j.input_value) for j in runnable]
        ext_ids = {j.id for j in external_drafts}

        def _bg_expand():
            final_ids = []
            failed_urls = []
            for jid, val in draft_snapshot:
                if closing_ev is not None and closing_ev.is_set():
                    return
                if self._process_resolution_id != req_id:
                    return
                if jid not in ext_ids:
                    final_ids.append(jid)
                    continue
                done_ev = threading.Event()
                holder = {"result": None}

                def _on_done(res, _ev=done_ev, _h=holder):
                    _h["result"] = res
                    _ev.set()

                self.app.input_resolver.submit(
                    [val],
                    expand_watch_list=False,
                    expand_external=True,
                    fallback_on_error=True,
                    on_done=_on_done,
                )
                done_ev.wait(timeout=30.0)
                res = holder["result"]
                if res is None or res.status in ("failed", "expired") or getattr(res, "failed_count", 0) > 0:
                    failed_urls.append(val)
                    final_ids.append(jid)
                    continue
                urls = [it.url for it in (res.items or []) if it.url]
                if len(urls) > 1:
                    try:
                        new_ids = queue_replace_expanded_item(jid, urls)
                        final_ids.extend(new_ids)
                    except Exception:
                        failed_urls.append(val)
                        final_ids.append(jid)
                else:
                    final_ids.append(jid)

            if closing_ev is not None and closing_ev.is_set():
                return
            self._resolution_ui_queue.put(("process_expand_done", req_id, final_ids, failed_urls))

        threading.Thread(target=_bg_expand, name="queue-external-expand", daemon=True).start()

    def _finish_process_after_expand(self, req_id, target_ids, failed_urls):
        if self._process_resolution_id != req_id:
            return
        self._process_resolution_id = None
        if failed_urls:
            messagebox.showwarning(
                "Aviso",
                f"Não foi possível expandir {len(failed_urls)} link(s) externo(s); "
                "o link original foi mantido na fila.",
            )
        self.refresh()
        if not self.app.start_queue_batch(target_ids, include_failed=True):
            self.set_processing(False)
            return
        self.app.select_tab("download")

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
            if not urls:
                messagebox.showinfo("Sucesso", "0 URLs importadas.")
                return
            self.import_urls_async(urls, notify_summary=True)
        except Exception as exc:
            messagebox.showerror("Erro", f"Erro ao importar: {exc}")

    def refresh(self):
        self._clear_pending_tree_rows()
        self._removed_queue_ids.clear()
        for item in self.queue_tree.get_children():
            self.queue_tree.delete(item)
        jobs = queue_list_gui_items(limit=100000, offset=0)
        rows = [
            (job.id, job.input_value, _display_status(job), job.created_at)
            for job in jobs
        ]
        if len(rows) <= 100:
            for job_id, url, status, added_at in rows:
                self._insert_queue_row(job_id, url, status, added_at)
        else:
            self._queue_tree_rows(rows, batch_size=50)

    def update_status(self, job_id, status):
        """Update the displayed status of a row in the Treeview (DB state is owned by app.jobs/app.queue)."""
        job_id_str = str(job_id)
        if self.queue_tree.exists(job_id_str):
            values = list(self.queue_tree.item(job_id_str)["values"])
            if values:
                values[1] = status
                self.queue_tree.item(job_id_str, values=values)

    def _insert_queue_row(self, job_id, url, status, added_at):
        date_str = "-"
        if isinstance(added_at, datetime):
            date_str = added_at.strftime("%d/%m/%Y")
        elif added_at:
            date_str = str(added_at)[:10]
        self.queue_tree.insert(
            "",
            tk.END,
            iid=str(job_id),
            values=(url, status, date_str),
        )
