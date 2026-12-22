"""
System Stats Panel - Painel de estatísticas do sistema
"""

import tkinter as tk
from tkinter import ttk
import time


class SystemStatsPanel(ttk.LabelFrame):
    """Painel com estatísticas gerais do sistema e processo"""
    
    def __init__(self, parent):
        super().__init__(parent, text="📈 Estatísticas Gerais", padding=(3, 2))
        
        self.start_time = None

        # Grid de estatísticas
        stats_grid = ttk.Frame(self)
        stats_grid.pack(fill=tk.X)

        # Linha 1
        row1 = ttk.Frame(stats_grid)
        row1.pack(fill=tk.X, pady=1)

        self.time_label = self._create_stat_label(row1, "⏱️ Tempo:", "00:00")
        self.disk_label = self._create_stat_label(row1, "Baixado:", "0.0 MiB")
        self.generated_label = self._create_stat_label(row1, "Arquivos gerados:", "N/D")
        self.network_label = self._create_stat_label(row1, "Rede:", "Inativa")
        self.backend_label = self._create_stat_label(row1, "Backend:", "N/D")

        # Linha 2
        row2 = ttk.Frame(stats_grid)
        row2.pack(fill=tk.X, pady=1)

        self.threads_label = self._create_stat_label(row2, "Threads Whisper:", "N/D")
        self.cpu_label = self._create_stat_label(row2, "CPU:", "N/D")

        self.gpu_label = self._create_stat_label(row2, "GPU:", "N/D")
        self.vram_label = self._create_stat_label(row2, "VRAM:", "N/D")

    def _create_stat_label(self, parent, title, value):
        """Cria um par de labels para estatística"""
        frame = ttk.Frame(parent)
        frame.pack(side=tk.LEFT, padx=6)

        title_label = ttk.Label(
            frame,
            text=title,
            font=("Segoe UI", 9)
        )
        title_label.pack(side=tk.LEFT)
        
        value_label = ttk.Label(
            frame,
            text=value,
            font=("Segoe UI", 9, "bold"),
            foreground="#007bff"
        )
        value_label.pack(side=tk.LEFT, padx=(5, 0))
        
        return value_label
    
    def start_timer(self):
        """Inicia o cronômetro"""
        self.start_time = time.time()
    
    def update_time(self, elapsed=None):
        """Atualiza o tempo decorrido"""
        if elapsed is None and self.start_time:
            elapsed = time.time() - self.start_time
        
        if elapsed:
            minutes = int(elapsed // 60)
            seconds = int(elapsed % 60)
            self.time_label.config(text=f"{minutes:02d}:{seconds:02d}")
    
    @staticmethod
    def _size(value):
        if value is None:
            return "N/D"
        if 0 < value < 1024:
            return f"{value} B"
        if 0 < value < 1024 ** 2:
            return f"{value / 1024:.1f} KiB"
        return f"{value / (1024 ** 2):.1f} MiB"

    def update_files(self, downloaded, generated):
        self.disk_label.config(text=self._size(downloaded))
        self.generated_label.config(text=self._size(generated))

    def update_threads(self, requested=None, effective=None, observed=None):
        setting = "N/D" if requested is None else ("Auto" if not requested else f"Pedido {requested}")
        self.threads_label.config(
            text=f"{setting} → {effective or 'N/D'} · observadas {observed or 'N/D'}"
        )

    def update_cpu(self, system=None, app=None, whisper=None):
        def pct(value):
            return "N/D" if value is None else f"{value:.0f}%"

        self.cpu_label.config(text=f"Sistema {pct(system)} · App {pct(app)} · Whisper {pct(whisper)}")

    def update_gpu(self, backend=None, percent=None, memory=None):
        self.backend_label.config(text=backend or "N/D")
        self.gpu_label.config(text="N/D" if percent is None else f"{percent}%")
        self.vram_label.config(text="N/D" if memory is None else f"{memory} MiB")

    def update_network(self, info):
        """Atualiza informação de rede"""
        self.network_label.config(text=info)

    def reset(self):
        """Reseta todas as estatísticas"""
        self.start_time = None
        self.time_label.config(text="00:00")
        self.update_files(0, None)
        self.update_threads()
        self.update_cpu()
        self.update_gpu()
        self.update_network("Inativa")
