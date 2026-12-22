"""
Stage Progress Panels - Painéis de progresso para Download, Conversão e Transcrição
"""

import tkinter as tk
from tkinter import ttk


class StageProgressPanels(ttk.Frame):
    """Três painéis de progresso independentes para cada etapa do processo"""

    STAGE_ORDER = ("download", "conversion", "transcription")

    def __init__(self, parent):
        super().__init__(parent)

        self._panel_pady = 3
        self._panel_padding = (8, 8)
        self._visible_stages = list(self.STAGE_ORDER)

        # Download Panel
        self.download_panel = self._create_stage_panel(
            "🌐 Download",
            "#007bff"
        )

        # Conversion Panel
        self.conversion_panel = self._create_stage_panel(
            "🎵 Conversão de Áudio",
            "#28a745"
        )

        # Transcription Panel
        self.transcription_panel = self._create_stage_panel(
            "🗣️ Transcrição",
            "#ffc107"
        )

        self._panels_by_stage = {
            "download": self.download_panel,
            "conversion": self.conversion_panel,
            "transcription": self.transcription_panel,
        }

    def _create_stage_panel(self, title, color):
        """Cria um painel de progresso individual"""
        frame = ttk.LabelFrame(self, text=title, padding=self._panel_padding)
        frame.pack(fill=tk.X, pady=self._panel_pady)

        # Progress bar
        progress = ttk.Progressbar(
            frame,
            length=500,
            mode='determinate'
        )
        progress.pack(fill=tk.X)

        # Info label
        info_label = ttk.Label(
            frame,
            text="Aguardando...",
            font=("Segoe UI", 9),
            foreground="#666666"
        )
        info_label.pack(anchor=tk.W, pady=(3, 0))

        return {
            'frame': frame,
            'progress': progress,
            'info_label': info_label,
            'indeterminate': False,
        }

    @staticmethod
    def _set_indeterminate(panel, active: bool):
        """Alterna modo indeterminado sem reiniciar animação se já estiver ativa."""
        bar = panel['progress']
        currently = bool(panel.get('indeterminate', False))
        if active:
            if not currently:
                bar.configure(mode='indeterminate')
                bar.start(25)
                panel['indeterminate'] = True
        else:
            if currently:
                try:
                    bar.stop()
                except tk.TclError:
                    pass
                try:
                    bar.configure(mode='determinate')
                except tk.TclError:
                    pass
                panel['indeterminate'] = False

    def stop_all_animations(self):
        """Para todas as barras indeterminadas ativas."""
        for stage in self.STAGE_ORDER:
            panel = self._panels_by_stage.get(stage)
            if panel is not None:
                self._set_indeterminate(panel, False)

    def set_visible_stages(self, stages):
        """Exibe apenas as etapas informadas, preservando a ordem fixa Download → Conversão → Transcrição."""
        if stages is None:
            desired = list(self.STAGE_ORDER)
        else:
            desired = [s for s in self.STAGE_ORDER if s in stages]
        if desired == self._visible_stages:
            return
        self._visible_stages = desired

        for stage in self.STAGE_ORDER:
            panel = self._panels_by_stage[stage]
            if stage not in desired:
                self._set_indeterminate(panel, False)
            panel['frame'].pack_forget()

        for stage in desired:
            frame = self._panels_by_stage[stage]['frame']
            frame.configure(padding=self._panel_padding)
            frame.pack(fill=tk.X, pady=self._panel_pady)

    def reset_conversion(self):
        """Reseta apenas o painel de conversão para o estado Aguardando."""
        self._set_indeterminate(self.conversion_panel, False)
        self.conversion_panel['progress']['value'] = 0
        self.conversion_panel['info_label'].config(text="Aguardando...")

    def get_visible_stages(self):
        """Retorna a lista ordenada de etapas atualmente visíveis."""
        return list(self._visible_stages)

    def set_compact(self, compact: bool):
        """Ajusta espaçamento dos painéis sem re-exibir painéis ocultos."""
        self._panel_padding = (8, 1 if compact else 8)
        self._panel_pady = 0 if compact else 3
        for stage in self.STAGE_ORDER:
            frame = self._panels_by_stage[stage]['frame']
            frame.configure(padding=self._panel_padding)
            if stage in self._visible_stages:
                frame.pack_configure(pady=self._panel_pady)

    def update_download(
        self,
        percent=0,
        speed_current="-",
        downloaded=0,
        total=0,
        eta="-",
        indeterminate=False,
        track_percent=None,
        failed=False,
    ):
        """
        Atualiza o painel de download
        """
        if failed:
            self._set_indeterminate(self.download_panel, False)
            self.download_panel['progress']['value'] = max(0, min(99, int(percent or 0)))
            self.download_panel['info_label'].config(text="❌ Falhou")
            return

        self._set_indeterminate(self.download_panel, bool(indeterminate))
        if not indeterminate:
            self.download_panel['progress']['value'] = max(0, min(100, int(percent or 0)))

        prefix = f"Faixa {int(track_percent)}%  " if (indeterminate and track_percent is not None) else ""
        if downloaded is None:
            info_text = f"{prefix}📦 N/D  🚀 {speed_current}  ⏱️ ETA: {eta}"
        elif total > 0:
            info_text = (
                f"{prefix}📦 {downloaded:.1f} MiB / {total:.1f} MiB  "
                f"🚀 {speed_current}  ⏱️ ETA: {eta}"
            )
        elif downloaded and downloaded > 0:
            info_text = f"{prefix}📦 {downloaded:.1f} MiB  🚀 {speed_current}  ⏱️ ETA: {eta}"
        else:
            info_text = f"{prefix}🚀 {speed_current}  ⏱️ ETA: {eta}"

        self.download_panel['info_label'].config(text=info_text)

    def update_conversion(
        self,
        percent=0,
        format_info="PCM 16kHz Mono",
        speed="1.0",
        size=0,
        indeterminate=False,
        message=None,
        failed=False,
    ):
        """
        Atualiza o painel de conversão
        """
        if failed:
            self._set_indeterminate(self.conversion_panel, False)
            self.conversion_panel['progress']['value'] = max(0, min(99, int(percent or 0)))
            self.conversion_panel['info_label'].config(text="❌ Falhou")
            return

        self._set_indeterminate(self.conversion_panel, bool(indeterminate))
        if not indeterminate:
            self.conversion_panel['progress']['value'] = max(0, min(100, int(percent or 0)))

        speed_clean = str(speed or "-").strip()
        speed_part = f"⚡ {speed_clean.removesuffix('x')}x realtime" if speed_clean not in ("-", "", "N/D") else "⚡ -"
        parts = [f"🔊 {format_info}"]
        if message:
            parts.append(str(message))
        parts.append(speed_part)
        if size and size > 0:
            parts.append(f"📏 {size:.1f} MiB")
        self.conversion_panel['info_label'].config(text="  ".join(parts))

    def update_transcription(
        self,
        percent=0,
        model="",
        threads=0,
        elapsed="00:00",
        words=0,
        indeterminate=False,
        message=None,
        failed=False,
    ):
        """
        Atualiza o painel de transcrição
        """
        if failed:
            self._set_indeterminate(self.transcription_panel, False)
            self.transcription_panel['progress']['value'] = max(0, min(99, int(percent or 0)))
            self.transcription_panel['info_label'].config(text="❌ Falhou")
            return

        self._set_indeterminate(self.transcription_panel, bool(indeterminate))
        if not indeterminate:
            self.transcription_panel['progress']['value'] = max(0, min(100, int(percent or 0)))

        model_name = model.split("/")[-1] if model else "N/A"

        parts = [f"🤖 {model_name}", f"🧵 Threads: {threads or 'Auto'}", f"⏱️ {elapsed}"]
        if message:
            parts.append(str(message))
        if words > 0:
            parts.append(f"📝 ~{words:,} palavras")

        self.transcription_panel['info_label'].config(text="  ".join(parts))

    def reset(self, *, preserve_visible: bool = False):
        """Reseta todos os painéis e para qualquer animação indeterminada."""
        self.stop_all_animations()
        if not preserve_visible:
            self.set_visible_stages(self.STAGE_ORDER)
        self.update_download()
        self.download_panel['info_label'].config(text="Aguardando...")

        self.update_conversion()
        self.conversion_panel['info_label'].config(text="Aguardando...")

        self.update_transcription()
        self.transcription_panel['info_label'].config(text="Aguardando...")
