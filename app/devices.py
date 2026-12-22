"""Processador ou placa de vídeo: o que o whisper-cli oferece e o que ele usa de fato. Sem Qt."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.transcriber import Transcriber
from utils.runtime_stats import new_process_group_kwargs, register_child, stop_child, unregister_child

_GPU = re.compile(r"^\s*Device (\d+): ([^,\n]+)(?:.*VRAM: (\d+) MiB)?", re.MULTILINE)


class ToolError(RuntimeError):
    """O programa não foi encontrado, não respondeu ou falhou."""


def run_tool(command: List[str], stop=None, *, env=None, timeout: float = 10.0, cwd=None) -> str:
    """Saída de um programa curto. Termina com o tempo limite ou quando a janela fecha."""
    with tempfile.TemporaryFile() as output:
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                       env=env, cwd=cwd, **new_process_group_kwargs())
        except FileNotFoundError as exc:
            raise ToolError("Não encontrado.") from exc
        except OSError as exc:
            raise ToolError(f"Não pôde ser aberto: {exc.strerror or exc}.") from exc
        if not register_child(process):
            raise ToolError("Interrompido.")
        try:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    process.wait(timeout=0.05)
                    break
                except subprocess.TimeoutExpired:
                    if stop is not None and stop.is_set():
                        raise ToolError("Interrompido.") from None
                    if time.monotonic() > deadline:
                        raise ToolError(f"Não respondeu em {timeout:g} segundos.") from None
        finally:
            try:
                stop_child(process)
            finally:
                unregister_child(process)
        output.seek(0)
        text = output.read(1_000_000).decode("utf-8", "replace")
    if process.returncode:
        last = next((line.strip() for line in reversed(text.splitlines()) if line.strip()), "")
        raise ToolError(f"Falhou (código {process.returncode}). {last[:200]}".strip())
    return text


def find_program(path: Optional[str]) -> Optional[str]:
    """Caminho completo de um programa configurado por caminho ou só pelo nome."""
    return shutil.which(os.path.expanduser(str(path or "").strip())) or None


def gpu_index(device: Optional[str]) -> Optional[int]:
    """Número da placa em ``gpu:N``; None para ``auto`` e ``cpu``."""
    match = re.fullmatch(r"gpu:(\d+)", str(device or ""))
    return int(match[1]) if match else None


def list_gpus(cli_path: str, stop=None) -> List[Dict[str, Any]]:
    """Placas na numeração do próprio whisper-cli, que pode ser diferente da do nvidia-smi."""
    found = find_program(cli_path)
    if not found:
        raise ToolError("Não encontrado.")
    text = run_tool([found, "-h"], stop, env=Transcriber(cli_path=found)._build_subprocess_env())
    return [{"device": f"gpu:{number}", "name": name.strip(), "memory_mib": int(memory) if memory else None}
            for number, name, memory in _GPU.findall(text)]


def device_name(backend: Optional[str]) -> str:
    """Nome para a tela do que a execução informou."""
    if backend == "CPU":
        return "Processador"
    if backend and backend.startswith("CUDA"):
        return f"Placa de vídeo ({backend})"
    return {"Misto": "Placa de vídeo e processador"}.get(backend or "", "Não identificado")


def gpu_failure_reason(error: Optional[str]) -> str:
    """O motivo, em uma linha, dentro do log inteiro do whisper-cli."""
    text = str(error or "").strip()
    if "out of memory" in text.lower():
        return "faltou memória na placa de vídeo"
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    marked = [line for line in lines if re.search(r"error|fail|gpu indispon", line, re.IGNORECASE)]
    return (marked or lines or ["motivo não informado"])[-1].removeprefix("GPU indisponível: ")[:200]


def confirm(values: Dict[str, Any], stop=None) -> Dict[str, Any]:
    """Transcreve um segundo e meio de silêncio e devolve o dispositivo que o whisper-cli usou."""
    from app import jobs

    if jobs.has_active_work():
        raise ToolError("Espere a fila terminar: o teste disputaria a placa de vídeo com o trabalho atual.")
    cli_path, model_path = values.get("whisper_cli"), values.get("whisper_model")
    found = find_program(cli_path)
    if not found:
        raise ToolError("O whisper-cli não foi encontrado.")
    model = Path(str(model_path or "").strip()).expanduser()
    if not model.is_file():
        raise ToolError("O modelo do Whisper não foi encontrado.")
    with tempfile.TemporaryDirectory(prefix="dispositivo_") as folder:
        audio = Path(folder) / "silencio.wav"
        with wave.open(str(audio), "wb") as sound:
            sound.setparams((1, 2, 16000, 0, "NONE", ""))
            sound.writeframes(bytes(48000))
        deadline = time.monotonic() + 120  # o modelo grande demora a carregar
        run = Transcriber(cli_path=found, model_path=str(model), language="pt",
                          use_gpu=values.get("whisper_use_gpu") in (True, "1"),
                          cancel_check_callback=lambda: time.monotonic() > deadline or stop is not None and stop.is_set())
        if not run.transcribe(str(audio), folder, duration=1.5):
            if time.monotonic() > deadline:
                raise ToolError("O whisper-cli não respondeu em 2 minutos.")
            raise ToolError(gpu_failure_reason(run.last_error))
    return {"backend": run.backend, "reason": run.gpu_problem}
