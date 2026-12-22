import queue
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import time

from gui.widgets.pipeline_badge import PipelineBadge
from gui.widgets.stage_progress_panel import StageProgressPanels
from gui.widgets.stats_panel import SystemStatsPanel
from gui.widgets.enhanced_log import EnhancedLog
from gui.widgets.nerd_panel import NerdPanel
from gui.widgets.context_menu import attach_entry_context_menu
from gui.widgets.tooltip import ToolTip


class DownloadTab(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self.start_time = None
        self.current_mode = "idle"
        self._resolving_request_id = None
        self._resolution_ui_queue = queue.SimpleQueue()
        self._resolution_pump_id = None
        self._create_widgets()

    def _create_widgets(self):
        # Outer padding
        outer = ttk.Frame(self)
        outer.pack(fill=tk.BOTH, expand=True, padx=14, pady=12)

        # --- Hero: URL input ---
        hero = ttk.LabelFrame(
            outer,
            text="Nova transcrição",
            padding=(16, 12),
            style="Card.TLabelframe",
        )
        hero.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(
            hero,
            text="Cole uma URL do YouTube ou de outro site (yt-dlp), ou escolha um arquivo local.",
            style="Subtitle.TLabel",
        ).pack(anchor=tk.W, pady=(0, 10))

        url_row = ttk.Frame(hero, style="Card.TFrame")
        url_row.pack(fill=tk.X)

        self.url_entry = ttk.Entry(url_row, style="Hero.TEntry")
        self.url_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))
        self.url_entry.bind("<Return>", lambda e: self._process_single())
        self.url_entry.bind("<Escape>", lambda e: self.url_entry.delete(0, tk.END))
        self._create_context_menu()
        ToolTip(
            self.url_entry,
            "YouTube (completo) ou outras URLs http(s) suportadas pelo yt-dlp "
            "(best-effort; sem DRM / Netflix etc.). Arquivo local: botão Arquivo.",
        )

        self.btn_process = ttk.Button(
            url_row,
            text="Processar",
            command=self._process_single,
            style="Primary.TButton",
        )
        self.btn_process.pack(side=tk.RIGHT)
        ToolTip(
            self.btn_process,
            "Processar a URL digitada (Enter). YouTube ou multi-site via yt-dlp.",
        )

        self.btn_local = ttk.Button(
            url_row,
            text="Arquivo",
            command=self._process_local_file,
            style="Secondary.TButton",
        )
        self.btn_local.pack(side=tk.RIGHT, padx=(0, 8))
        ToolTip(self.btn_local, "Selecionar arquivo local de audio/video")

        # --- Status + progress card ---
        status_card = ttk.LabelFrame(
            outer,
            text="Progresso",
            padding=(14, 10),
            style="Card.TLabelframe",
        )
        status_card.pack(fill=tk.X, pady=(0, 10))

        self.pipeline_badge = PipelineBadge(status_card)
        self.pipeline_badge.pack(fill=tk.X, pady=(0, 8))

        self.stage_panels = StageProgressPanels(status_card)
        self.stage_panels.pack(fill=tk.X)

        self.stats_panel = SystemStatsPanel(status_card)
        self.stats_panel.pack(fill=tk.X, pady=(8, 0))

        control_frame = ttk.Frame(status_card, style="Card.TFrame")
        control_frame.pack(fill=tk.X, pady=(10, 0))

        self.btn_cancel = ttk.Button(
            control_frame,
            text="Cancelar",
            command=self.app.cancel_process,
            state=tk.DISABLED,
            style="Secondary.TButton",
        )
        self.btn_cancel.pack(side=tk.RIGHT)
        ToolTip(self.btn_cancel, "Cancelar o processamento atual (Esc)")

        # --- NERD (collapsed by default) ---
        self.nerd_panel = NerdPanel(outer)
        self.nerd_panel.pack(fill=tk.X, pady=(0, 8))

        # --- Log ---
        log_card = ttk.LabelFrame(
            outer,
            text="Log",
            padding=(10, 8),
            style="Card.TLabelframe",
        )
        log_card.pack(fill=tk.BOTH, expand=True)

        self.log = EnhancedLog(log_card)
        self.log.pack(fill=tk.BOTH, expand=True)

    def _create_context_menu(self):
        """Cria menu de contexto para o campo de URL (Botão Direito)"""
        menu = attach_entry_context_menu(self.url_entry)
        menu.add_separator()
        menu.add_command(label="🔗 Colar URL do Clipboard", command=self._paste_url_from_clipboard)

    @staticmethod
    def is_clipboard_media_url(text: str) -> bool:
        """True for any http(s) URL suitable for paste/process (YouTube or multi-site)."""
        from core.url_resolver import is_http_url

        return is_http_url((text or "").strip())

    def _paste_url_from_clipboard(self):
        """Cola URL do clipboard no campo se for http(s) (YouTube ou multi-site)."""
        try:
            clip = self.clipboard_get().strip()
            if clip and self.is_clipboard_media_url(clip):
                self.url_entry.delete(0, tk.END)
                self.url_entry.insert(0, clip)
        except tk.TclError:
            pass

    def check_clipboard_url(self):
        """Se campo URL vazio e clipboard tem URL http(s), auto-preenche."""
        if self.url_entry.get().strip():
            return
        try:
            clip = self.clipboard_get().strip()
            if clip and self.is_clipboard_media_url(clip):
                self.url_entry.delete(0, tk.END)
                self.url_entry.insert(0, clip)
                self.url_entry.select_range(0, "end")
        except tk.TclError:
            pass

    def _process_single(self):
        url = self.url_entry.get().strip()

        # Se vazio, tentar clipboard antes de reclamar
        if not url:
            try:
                clip = self.clipboard_get().strip()
                if clip and self.is_clipboard_media_url(clip):
                    if messagebox.askyesno(
                        "Clipboard Detectado",
                        f"Encontrei uma URL no clipboard:\n\n{clip}\n\nDeseja processar?"
                    ):
                        self.url_entry.insert(0, clip)
                        url = clip
                    else:
                        return
                else:
                    messagebox.showwarning("Aviso", "Digite uma URL valida.")
                    return
            except tk.TclError:
                messagebox.showwarning("Aviso", "Digite uma URL valida.")
                return

        if not url:
            return

        # Prevent duplicate jobs / duplicate resolutions on rapid repeated clicks
        if self._resolving_request_id is not None:
            return
        if self.app._is_busy():
            messagebox.showwarning("Aviso", "Ha um processamento em andamento.")
            return

        from core.url_resolver import (
            canonicalize_watch_url,
            classify_youtube_url,
            is_http_url,
            is_youtube_url,
        )

        if is_youtube_url(url):
            kind = classify_youtube_url(url)
            if kind == "playlist":
                self.log.log("📋 Expandindo playlist…", "info")
                self._start_async_resolution(
                    url,
                    expand_watch_list=False,
                    ask_confirm_multi=True,
                    is_youtube_playlist=True,
                )
                return
            if kind == "video_with_playlist_context":
                # Default: only the video; optional expand entire list
                expand_list = messagebox.askyesno(
                    "Video com playlist",
                    "Esta URL aponta para um video dentro de uma playlist.\n\n"
                    "Sim = processar so este video\n"
                    "Nao = expandir a playlist inteira",
                )
                # askyesno: True = Yes = only this video (no network needed)
                if expand_list:
                    self.app.start_urls([canonicalize_watch_url(url)])
                    self.url_entry.delete(0, tk.END)
                    return
                self.log.log("📋 Expandindo playlist…", "info")
                self._start_async_resolution(
                    url,
                    expand_watch_list=True,
                    ask_confirm_multi=False,
                    is_youtube_playlist=True,
                )
                return

            self.app.start_urls([canonicalize_watch_url(url)])
            self.url_entry.delete(0, tk.END)
            return

        # Non-YouTube HTTP: generic multi-site expand off the UI thread
        if is_http_url(url):
            self.log.log("🔍 Inspecionando URL multi-site…", "info")
            self._start_async_resolution(
                url,
                expand_watch_list=False,
                ask_confirm_multi=True,
                is_youtube_playlist=False,
            )
            return

        self.app.start_urls([url])
        self.url_entry.delete(0, tk.END)

    def _start_async_resolution(
        self,
        url: str,
        *,
        expand_watch_list: bool,
        ask_confirm_multi: bool,
        is_youtube_playlist: bool,
    ) -> None:
        self.btn_process.config(state=tk.DISABLED)
        self.btn_local.config(state=tk.DISABLED)
        self.btn_cancel.config(state=tk.NORMAL)

        def _on_log(msg: str) -> None:
            if not self.app._closing.is_set():
                self._resolution_ui_queue.put(("log", msg))

        def _on_done(result) -> None:
            if self.app._closing.is_set():
                return
            self._resolution_ui_queue.put(
                ("done", result, url, ask_confirm_multi, is_youtube_playlist)
            )

        import uuid

        req_id = uuid.uuid4().hex
        self._resolving_request_id = req_id
        self._ensure_resolution_pump()
        self.app.input_resolver.submit(
            [url],
            request_id=req_id,
            expand_watch_list=expand_watch_list,
            on_log=_on_log,
            on_done=_on_done,
        )

    def _ensure_resolution_pump(self) -> None:
        if self._resolution_pump_id is None and not self.app._closing.is_set():
            self._resolution_pump_id = self.after(15, self._pump_resolution_queue)

    def _pump_resolution_queue(self) -> None:
        self._resolution_pump_id = None
        if self.app._closing.is_set():
            return
        while True:
            try:
                item = self._resolution_ui_queue.get_nowait()
            except queue.Empty:
                break
            kind = item[0]
            if kind == "log":
                self.log.log(item[1], "info")
            elif kind == "done":
                _, result, orig_url, ask_multi, is_yt_pl = item
                self._handle_resolution_done(
                    result,
                    original_url=orig_url,
                    ask_confirm_multi=ask_multi,
                    is_youtube_playlist=is_yt_pl,
                )
        if self._resolving_request_id is not None and not self.app._closing.is_set():
            self._resolution_pump_id = self.after(15, self._pump_resolution_queue)

    def _handle_resolution_done(
        self,
        result,
        *,
        original_url: str,
        ask_confirm_multi: bool,
        is_youtube_playlist: bool,
    ) -> None:
        # Discard stale / cancelled / closing results
        if self.app._closing.is_set():
            return
        if result.request_id != self._resolving_request_id:
            return
        self._resolving_request_id = None

        if result.status == "cancelled":
            self._restore_idle_buttons()
            return
        if result.status in ("expired", "failed"):
            self.log.log(f"⚠️ Resolução interrompida ({result.status}): {result.error or ''}", "warning")
            self._restore_idle_buttons()
            return

        urls = result.urls
        if is_youtube_playlist and not urls:
            self._restore_idle_buttons()
            messagebox.showwarning("Playlist", "Nao foi possivel expandir a playlist.")
            return

        if ask_confirm_multi:
            if is_youtube_playlist:
                if not messagebox.askyesno(
                    "Playlist detectada",
                    f"Esta URL e uma playlist com {len(urls)} video(s).\n\n"
                    f"Deseja processar todos agora?",
                ):
                    self._restore_idle_buttons()
                    return
            elif len(urls) > 1:
                if not messagebox.askyesno(
                    "Playlist/set detectado",
                    f"Esta URL parece uma playlist/set com {len(urls)} item(ns) "
                    f"(suporte best-effort via yt-dlp).\n\n"
                    f"Deseja processar todos agora?",
                ):
                    self._restore_idle_buttons()
                    return

        started = self.app.start_urls(urls if urls else [original_url])
        if started is False:
            self._restore_idle_buttons()
            return
        self.url_entry.delete(0, tk.END)

    def _restore_idle_buttons(self) -> None:
        if not self.app.active_job_id:
            self.btn_process.config(state=tk.NORMAL)
            self.btn_local.config(state=tk.NORMAL)
            self.btn_cancel.config(state=tk.DISABLED)

    def cancel_pending_resolution(self) -> bool:
        req_id = self._resolving_request_id
        if self._resolution_pump_id is not None:
            try:
                self.after_cancel(self._resolution_pump_id)
            except Exception:
                pass
            self._resolution_pump_id = None
        if not req_id:
            return False
        self._resolving_request_id = None
        cancelled = self.app.input_resolver.cancel(req_id)
        try:
            self._restore_idle_buttons()
        except Exception:
            pass
        return cancelled

    def _process_local_file(self):
        filetypes = [
            (
                "Video",
                ("*.mp4", "*.MP4", "*.mkv", "*.MKV", "*.mov", "*.MOV", "*.webm", "*.WEBM", "*.avi", "*.AVI"),
            ),
            (
                "Audio",
                ("*.wav", "*.WAV", "*.mp3", "*.MP3", "*.m4a", "*.M4A", "*.aac", "*.AAC", "*.flac", "*.FLAC", "*.ogg", "*.OGG"),
            ),
            ("Todos", "*"),
        ]
        filepath = filedialog.askopenfilename(filetypes=filetypes)
        if not filepath:
            return
        self.app.start_local_file(filepath)

    def set_processing(self, processing):
        if processing:
            self.btn_process.config(state=tk.DISABLED)
            self.btn_local.config(state=tk.DISABLED)
            self.btn_cancel.config(state=tk.NORMAL)
            self.reset_progress()
            self.start_time = time.time()
            self.stats_panel.start_timer()
            self.log.add_separator() # Separa visualmente do log anterior
        else:
            self.btn_process.config(state=tk.NORMAL)
            self.btn_local.config(state=tk.NORMAL)
            self.btn_cancel.config(state=tk.DISABLED)

    def set_pipeline_mode(self, mode, visible_stages=None):
        """
        Define o modo do pipeline

        Args:
            mode: 'idle', 'streaming', 'traditional', 'traditional_hq', 'video', 'local'
            visible_stages: lista opcional de etapas visíveis
        """
        self.current_mode = mode
        badge_mode = "traditional" if mode in ("local", "traditional_hq") else mode
        self.pipeline_badge.set_mode(badge_mode)
        if visible_stages is not None and hasattr(self.stage_panels, "set_visible_stages"):
            self.stage_panels.set_visible_stages(visible_stages)
        self.log.log(f"📊 Modo de pipeline: {mode.upper()}", "info")

    def set_visible_stages(self, stages):
        """Exibe apenas as etapas previstas/executadas."""
        if hasattr(self.stage_panels, "set_visible_stages"):
            self.stage_panels.set_visible_stages(stages)

    def update_progress(self, message):
        """Atualiza progresso geral (compatibilidade com código antigo)"""
        self.log.log(str(message), "info")

    def update_download_progress(
        self,
        percent,
        speed,
        eta,
        downloaded=0,
        total=0,
        indeterminate=False,
        track_percent=None,
        failed=False,
    ):
        """Atualiza progresso de download"""
        self.stage_panels.update_download(
            percent=percent,
            speed_current=speed,
            downloaded=downloaded,
            total=total,
            eta=eta,
            indeterminate=indeterminate,
            track_percent=track_percent,
            failed=failed,
        )

        # Atualizar tempo decorrido
        if self.start_time:
            elapsed = time.time() - self.start_time
            self.stats_panel.update_time(elapsed)

    def update_conversion_progress(
        self,
        percent,
        format_info="PCM 16kHz Mono",
        speed="1.0",
        size=0,
        indeterminate=False,
        message=None,
        failed=False,
    ):
        """Atualiza progresso de conversão"""
        self.stage_panels.update_conversion(
            percent=percent,
            format_info=format_info,
            speed=speed,
            size=size,
            indeterminate=indeterminate,
            message=message,
            failed=failed,
        )

    def update_transcription_progress(
        self,
        percent,
        elapsed,
        model="",
        threads=0,
        words=0,
        indeterminate=False,
        message=None,
        failed=False,
    ):
        """Atualiza progresso de transcrição"""
        self.stage_panels.update_transcription(
            percent=percent,
            model=model,
            threads=threads,
            elapsed=elapsed,
            words=words,
            indeterminate=indeterminate,
            message=message,
            failed=failed,
        )

        # Atualizar tempo
        if self.start_time:
            actual_elapsed = time.time() - self.start_time
            self.stats_panel.update_time(actual_elapsed)

    def update_stats(self, **kwargs):
        if "downloaded_bytes" in kwargs:
            self.stats_panel.update_files(kwargs["downloaded_bytes"], kwargs.get("generated_bytes"))

    def update_nerd_download(self, **kwargs):
        """Atualiza painel NERD - seção de download"""
        self.nerd_panel.update_download_stats(**kwargs)

    def update_nerd_conversion(self, **kwargs):
        """Atualiza painel NERD - seção de conversão"""
        self.nerd_panel.update_conversion_stats(**kwargs)

    def update_nerd_transcription(self, **kwargs):
        """Atualiza painel NERD - seção de transcrição"""
        self.nerd_panel.update_transcription_stats(**kwargs)

    def update_nerd_filesystem(self, **kwargs):
        """Atualiza painel NERD - seção de filesystem"""
        self.nerd_panel.update_filesystem_stats(**kwargs)

    def finish_progress(self, success=True):
        """Finaliza o progresso sem forçar 100% em etapas que não publicaram sua própria conclusão."""
        if hasattr(self.stage_panels, "stop_all_animations"):
            self.stage_panels.stop_all_animations()
        if success:
            self.log.log("✅ Processo concluído com sucesso!", "success")
        self.pipeline_badge.set_mode("idle")

    def reset_progress(self):
        """Reseta todos os indicadores de progresso"""
        self.stage_panels.reset()
        self.stats_panel.reset()
        self.nerd_panel.reset()
        self.pipeline_badge.set_mode("idle")
        self.current_mode = "idle"
        self.start_time = None

    def log_message(self, message, level="info"):
        """
        Adiciona mensagem ao log
        
        Args:
            message: Texto da mensagem
            level: 'info', 'success', 'warning', 'error', 'debug'
        """
        self.log.log(message, level)
