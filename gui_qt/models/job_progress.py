"""Traduz o progresso gravado pelo trabalho para o que a tela mostra. Sem Qt."""

import time
from dataclasses import dataclass, field

STAGES = {"download": "Download", "conversion": "Conversão", "transcription": "Transcrição"}
MODES = {
    "streaming": "Baixa e converte ao mesmo tempo",
    "traditional": "Baixa e depois converte",
    "traditional_hq": "Áudio em máxima qualidade",
    "video": "Baixa o vídeo e extrai o áudio",
    "local": "Arquivo local",
}
_DETAILS = (
    ("nerd_download", "Download", (("format", "Formato"), ("codec", "Codec"), ("fragments", "Fragmentos"),
                                   ("ytdlp_version", "yt-dlp"), ("cookies", "Cookies"))),
    ("nerd_conversion", "Conversão", (("ffmpeg_command", "FFmpeg"), ("sample_rate", "Amostragem"),
                                      ("channels", "Canais"), ("output_bitrate", "Saída"))),
    ("nerd_transcription", "Transcrição", (("model", "Modelo"), ("backend", "Motor"),
                                           ("language_prob", "Idioma"), ("speed", "Velocidade"),
                                           ("processing_time", "Tempo"))),
    ("nerd_filesystem", "Arquivos", (("output_dir", "Pasta"), ("video_id", "Código do vídeo"))),
)
_EMPTY = (None, "", "-", "N/A", "N/D")


@dataclass
class Progress:
    mode: str = ""
    stages: list = field(default_factory=list)  # (código, nome, pending|active|done|failed)
    percent: int | None = None  # None: sem medida real
    message: str = ""
    stats: list = field(default_factory=list)
    details: list = field(default_factory=list)  # (seção, [(nome, valor)])


def clock(seconds):
    minutes, s = divmod(max(0, int(seconds)), 60)
    hours, m = divmod(minutes, 60)
    return f"{hours}:{m:02}:{s:02}" if hours else f"{m:02}:{s:02}"


def size(value):
    if value < 1024 ** 2:
        return f"{max(1, value / 1024):.0f} KB"
    unit, name = (1024 ** 3, "GB") if value >= 1024 ** 3 else (1024 ** 2, "MB")
    return f"{value / unit:.1f} {name}".replace(".", ",")


def _recent(moment, now, limit):
    return moment is not None and 0 <= now - moment <= limit


def _state(data):
    if data is None or data.get("waiting"):
        return "pending"
    if data.get("failed"):
        return "failed"
    if not data.get("indeterminate") and (data.get("percent") or 0) >= 100:
        return "done"
    return "active"


def _message(code, data, speed):
    parts = [str(data.get("message") or "")]
    if code == "download":
        done, total = data.get("downloaded_mb") or 0, data.get("total_mb") or 0
        if total:
            parts.append(f"{size(done * 1024 ** 2)} de {size(total * 1024 ** 2)}")
        eta = data.get("eta")
        if speed and eta not in (*_EMPTY, "Unknown"):
            parts.append(f"faltam {eta}")
    elif code == "conversion" and data.get("speed") not in _EMPTY:
        parts.append(f"velocidade {data['speed']}")
    elif code == "transcription" and data.get("words"):
        parts.append(f"{data['words']} palavras")
    return " · ".join(p for p in parts if p)


def read(progress, *, running=True, cpu=(None, None), elapsed=None, now=None):
    now = time.monotonic() if now is None else now
    progress = progress or {}
    data = progress.get("by_stage") or ({progress["stage"]: progress} if progress.get("stage") else {})
    stats = data.get("stats") or {}
    item = stats.get("item_index")

    def get(code):
        """Dados da etapa, se forem do item atual."""
        value = data.get(code)
        if isinstance(value, dict) and value.get("item_index") in (None, item):
            return value
        return None

    result = Progress()
    pipeline = get("pipeline_mode") or {}
    result.mode = MODES.get(pipeline.get("mode"), "")
    if "convert" in data:
        codes = {"convert": "Conversão"}
    else:
        visible = pipeline.get("visible_stages") or []
        codes = {code: name for code, name in STAGES.items() if code in visible or get(code)}
        codes = codes or STAGES
    result.stages = [(code, name, _state(get(code))) for code, name in codes.items()]

    download = get("download") or {}
    speed = download.get("speed")
    if not running or speed in _EMPTY or not _recent(download.get("sample_at"), now, 3):
        speed = None
    elif "unknown" in speed.lower():
        speed = "sem medida"

    # Com download e conversão juntos, o download é o que tem medida do total.
    states = {code: state for code, _, state in result.stages}
    order = [c for c in ("convert", "transcription", "download", "conversion") if c in states]
    current = next((c for c in order if states[c] == "failed"), None)
    current = current or next((c for c in order if states[c] == "active"), None)
    if current:
        value = get(current)
        result.message = _message(current, value, speed)
        if not value.get("indeterminate"):
            result.percent = max(0, min(100, int(value.get("percent") or 0)))

    transcription = get("transcription") or {}
    live = running and not stats.get("item_finished")
    lines = result.stats
    if elapsed is not None:
        lines.append(("Tempo", clock(elapsed)))
    if speed:
        lines.append(("Rede", speed))
    for key, name in (("downloaded_bytes", "Baixado"), ("generated_bytes", "Gerado")):
        if stats.get(key):
            lines.append((name, size(stats[key])))
    threads = transcription.get("threads") or transcription.get("effective_threads")
    if threads:
        lines.append(("Threads", str(threads)))
    system, app = cpu
    if running and system is not None:
        lines.append(("CPU", f"{system:.0f}%"))
    if running and app is not None:
        lines.append(("Aplicativo", f"{app:.0f}%"))
    whisper = transcription.get("whisper_cpu_percent")
    if live and whisper is not None and _recent(transcription.get("sample_at"), now, 3):
        lines.append(("Whisper", f"{whisper:.0f}%"))
    gpu = transcription.get("gpu_percent")
    if live and gpu is not None and _recent(transcription.get("gpu_sample_at"), now, 4):
        lines.append(("GPU", f"{gpu:.0f}%"))

    for code, name, fields in _DETAILS:
        value = data.get(code) or {}
        rows = []
        for key, label in fields:
            content = value.get(key)
            if key == "cookies" and content is not None:
                content = "em uso" if content else "sem uso"
            if content not in _EMPTY:
                rows.append((label, str(content)))
        if rows:
            result.details.append((name, rows))
    if result.mode:
        result.details.insert(0, ("Modo", [("Caminho", result.mode)]))
    return result
