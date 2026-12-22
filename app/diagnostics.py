"""Estado, caminho e versão dos programas usados pelo aplicativo. Só consulta; não instala nem altera. Sem Qt."""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import platform
import re
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from app import components
from app.devices import ToolError, find_program, list_gpus, run_tool
from core.transcriber import Transcriber

OK, MISSING, PROBLEM = "ok", "missing", "problem"


@dataclass(frozen=True)
class Component:
    name: str
    state: str  # ok, missing, problem
    needed: str  # para que serve
    optional: bool = False
    version: str = ""
    path: str = ""
    detail: str = ""


def _first(text: str, pattern: Optional[str]) -> str:
    match = re.search(pattern, text) if pattern else None
    return match[1] if match else ""


def _application(values, stop):
    from config import Config

    return Component("Aplicativo", OK, "", version=f"Python {platform.python_version()}",
                     path=str(Path(__file__).resolve().parents[1]), detail=f"Dados em {Config().data_dir}")


def _ytdlp(values, stop):
    needed = "Baixar da internet"
    updated = components.ytdlp_dir()
    if updated:
        return Component("yt-dlp", OK, needed, version=components.ytdlp_version(), path=str(updated / "yt_dlp"),
                         detail="Atualizado pelo aplicativo.")
    spec = importlib.util.find_spec("yt_dlp")
    if spec is None:
        return Component("yt-dlp", MISSING, needed, detail=f"Não instalado em {sys.prefix}.")
    return Component("yt-dlp", OK, needed, version=importlib.metadata.version("yt-dlp"),
                     path=str(Path(spec.origin).parent))


def _program(name, needed, path, stop, args, pattern, env=None):
    found = find_program(path)
    if not found:
        return Component(name, MISSING, needed, path=str(path or ""))
    try:
        text = run_tool([found, *args], stop, env=env)
    except ToolError as exc:
        return Component(name, PROBLEM, needed, path=found, detail=str(exc))
    return Component(name, OK, needed, version=_first(text, pattern), path=found)


def _ffmpeg(values, stop):
    return _program("FFmpeg", "Converter e transcrever", values.get("ffmpeg_path"), stop,
                    ["-version"], r"ffmpeg version (\S+)")


def _ffprobe(values, stop):
    # A mesma escolha do conversor: ao lado do FFmpeg ou, sem ele, no sistema.
    ffmpeg = find_program(values.get("ffmpeg_path")) or find_program("ffmpeg")
    beside = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix) if ffmpeg else None
    return _program("FFprobe", "Converter e transcrever", str(beside) if beside and beside.exists() else "ffprobe",
                    stop, ["-version"], r"ffprobe version (\S+)")


def _whisper(values, stop):
    path = values.get("whisper_cli")
    found = find_program(path)
    env = Transcriber(cli_path=found)._build_subprocess_env() if found else None
    result = _program("Whisper", "Transcrever", path, stop, ["--version"], r"whisper\.cpp version: (\S+)", env)
    if result.state == PROBLEM:  # versões antigas não têm --version
        result = _program("Whisper", "Transcrever", path, stop, ["-h"], None, env)
    return result


def _model(values, stop):
    return _ggml("Modelo do Whisper", "Transcrever", values.get("whisper_model"))


def _voice_model(values, stop):
    path = str(values.get("whisper_vad_model") or "").strip()
    if not path or values.get("whisper_vad_enabled") in (False, "0"):
        return None
    return _ggml("Modelo de detecção de voz", "Pular trechos sem fala", path, optional=True)


def _ggml(name, needed, path, optional=False):
    file = Path(str(path or "").strip()).expanduser()
    if not file.is_file():
        return Component(name, MISSING, needed, optional, path=str(path or ""))
    with open(file, "rb") as data:
        valid = data.read(4) == b"lmgg"
    if not valid:
        return Component(name, PROBLEM, needed, optional, path=str(file), detail="Não é um modelo do whisper.cpp.")
    return Component(name, OK, needed, optional, path=str(file),
                     version=f"{file.stat().st_size / 1024 ** 2:.0f} MB")


def _gpu(values, stop):
    name, needed = "Placa de vídeo", "Transcrever mais rápido"
    try:
        gpus = list_gpus(values.get("whisper_cli"), stop)
    except ToolError:
        return Component(name, MISSING, needed, True, detail="Só pode ser conferida com o Whisper funcionando.")
    if not gpus:
        return Component(name, MISSING, needed, True, detail="O Whisper não encontrou placa compatível.")
    shown = [gpu["name"] + (f" ({gpu['memory_mib'] / 1024:.0f} GB)" if gpu["memory_mib"] else "") for gpu in gpus]
    return Component(name, OK, needed, True, version=", ".join(shown))


def _ollama(values, stop):
    needed = "Chat e aprimorar transcrições"
    url = str(values.get("ollama_url") or "").strip().rstrip("/")

    def ask(path):
        with urllib.request.urlopen(url + path, timeout=3) as answer:
            return json.loads(answer.read(5_000_000))

    try:
        version = str(ask("/api/version").get("version") or "")
        installed = {str(model.get("name")) for model in ask("/api/tags").get("models") or ()}
    except Exception:  # fechado, endereço errado ou outro serviço na porta
        return Component("Ollama", MISSING, needed, True, path=url, detail="Não respondeu.")
    wanted = {str(values.get(key) or "").strip() for key in ("ollama_model", "transcript_improvement_model")} - {""}
    absent = sorted(model for model in wanted if not {model, f"{model}:latest"} & installed)
    return Component("Ollama", PROBLEM if absent else OK, needed, True, version, url,
                     f"Modelo não instalado: {', '.join(absent)}." if absent else "")


def _memory(values, stop):
    from core import rag_bridge

    needed = "Busca do chat na biblioteca"
    chosen = str(values.get("rag_sqlite_cli") or "").strip()
    command = [chosen] if find_program(chosen) else rag_bridge.resolve_cli()
    found = find_program(command[0])
    if not found:
        return Component("Memória (rag-sqlite)", MISSING, needed, True, path=chosen)
    try:
        run_tool([found, *command[1:], "--help"], stop)
    except ToolError as exc:
        return Component("Memória (rag-sqlite)", PROBLEM, needed, True, path=command[-1], detail=str(exc))
    return Component("Memória (rag-sqlite)", OK, needed, True, path=found if len(command) == 1 else command[-1])


CHECKS = (_application, _ytdlp, _ffmpeg, _ffprobe, _whisper, _model, _voice_model, _gpu, _ollama, _memory)


def check(values: Dict[str, Any], stop=None, publish=lambda component: None) -> List[Component]:
    """Confere cada programa com os valores recebidos, inclusive os ainda não salvos na tela."""
    found = []
    for test in CHECKS:
        if stop is not None and stop.is_set():
            break
        component = test(values, stop)
        if component is not None:
            found.append(component)
            publish(component)
    return found


def last_run() -> Optional[Dict[str, Any]]:
    """Dispositivo que a última transcrição concluída usou de verdade, e por que não foi a placa."""
    from app import jobs

    for job in jobs.list_jobs(status="done", limit=30):
        stages = (job.progress or {}).get("by_stage") or {}
        backend = (stages.get("transcription") or {}).get("backend")
        if backend and backend != "Verificando":
            reason = (stages.get("nerd_transcription") or {}).get("gpu_problem")
            return {"backend": backend, "reason": reason, "finished_at": job.finished_at}
    return None
