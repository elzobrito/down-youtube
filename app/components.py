"""Atualização do yt-dlp e download conferido de arquivos. Nada acontece sem um pedido explícito. Sem Qt.

A versão baixada fica em ``<dados>/components``, ao lado da que veio com o aplicativo, que nunca é alterada.
Só passa a valer quando ``yt-dlp.json`` aponta para ela, e isso é a última etapa: uma atualização
interrompida em qualquer ponto deixa a versão anterior em uso.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import queue
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterator, Optional
from urllib.parse import urlsplit

from app.devices import ToolError, run_tool
from config import assert_write_allowed
from core.download_process import (
    usable_ytdlp, version_numbers, ytdlp_dir, ytdlp_folder, ytdlp_record, ytdlp_version,
)

PYPI = "https://pypi.org/pypi/yt-dlp/json"
PYPI_FILES = "https://files.pythonhosted.org/"
NETWORK_TIMEOUT = 30
SPARE = 200 * 1024 ** 2  # espaço que deve continuar livre depois do download
PARTIAL = ".baixando-"
ABANDONED = 24 * 3600  # restos de um download interrompido por queda do computador

# O mesmo que core/download_process.py usa do yt-dlp.
_TRY = ("import yt_dlp, yt_dlp.networking, yt_dlp.utils; yt_dlp.networking.Request; yt_dlp.utils.DownloadError; "
        "yt_dlp.YoutubeDL({'quiet': True}).close(); print(yt_dlp.version.__version__); print(yt_dlp.__file__)")


class ComponentError(RuntimeError):
    """O download ou a instalação não foi concluído. O que já existia continua valendo."""


class Stopped(ComponentError):
    def __init__(self):
        super().__init__("Interrompido. Nada foi alterado.")


def size_text(size: float) -> str:
    return f"{size / 1024 ** 3:.1f} GB".replace(".", ",") if size >= 1024 ** 3 else f"{size / 1024 ** 2:.0f} MB"


# Download


def _stream(url: str, stop) -> Iterator[bytes]:
    """Blocos da resposta. A leitura fica em outra thread: uma conexão parada não atrasa o pedido de parar."""
    blocks: queue.Queue = queue.Queue(maxsize=8)
    gone = threading.Event()

    def put(item):
        while not gone.is_set():
            try:
                return blocks.put(item, timeout=0.2)
            except queue.Full:
                pass

    def read():
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=NETWORK_TIMEOUT) as answer:
                if urlsplit(answer.url).scheme != urlsplit(url).scheme:
                    raise ComponentError("O site desviou para um endereço sem proteção. Nada foi alterado.")
                while not gone.is_set():
                    block = answer.read(256 * 1024)
                    put(block)
                    if not block:
                        return
        except BaseException as exc:
            put(exc)

    threading.Thread(target=read, name="component-download", daemon=True).start()
    try:
        while True:
            if stop is not None and stop.is_set():
                raise Stopped
            try:
                block = blocks.get(timeout=0.05)
            except queue.Empty:
                continue
            if isinstance(block, urllib.error.HTTPError):
                raise ComponentError(f"O site recusou o pedido (código {block.code}). Nada foi alterado.") from block
            if isinstance(block, (OSError, http.client.HTTPException)):
                raise ComponentError("A conexão falhou. Confira a internet e tente de novo. Nada foi alterado.") from block
            if isinstance(block, BaseException):
                raise block
            if not block:
                return
            yield block
    finally:
        gone.set()


def fetch(url: str, folder: Path, size: int, sha256: str, stop=None, publish=lambda text: None) -> Path:
    """Baixa para um arquivo provisório de ``folder``, já com tamanho e SHA-256 conferidos.

    Quem chama testa o arquivo e só então o põe no lugar definitivo, ou o apaga.
    """
    folder = assert_write_allowed(folder, operation="component_download")
    folder.mkdir(parents=True, exist_ok=True)
    _sweep(folder, PARTIAL)
    free = shutil.disk_usage(folder).free
    if free < size + SPARE:
        raise ComponentError(f"Falta espaço: são necessários {size_text(size + SPARE)} e há {size_text(free)} livres.")
    handle, name = tempfile.mkstemp(prefix=PARTIAL, dir=folder)
    partial, digest, received, shown = Path(name), hashlib.sha256(), 0, 0.0
    try:
        with open(handle, "wb") as out:
            for block in _stream(url, stop):
                received += len(block)
                if received > size:
                    break
                out.write(block)
                digest.update(block)
                if time.monotonic() - shown > 0.2:
                    shown = time.monotonic()
                    publish(f"Baixando: {size_text(received)} de {size_text(size)} ({received * 100 // size}%)")
            out.flush()
            os.fsync(out.fileno())
        if received != size or digest.hexdigest() != sha256:
            raise ComponentError("O arquivo recebido está incompleto ou não é o original. Nada foi alterado.")
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise ComponentError(f"Não foi possível gravar o arquivo: {exc.strerror or exc}. Nada foi alterado.") from exc
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return partial


def _sweep(folder: Path, prefix: str, keep=()) -> None:
    """Apaga restos antigos de downloads. Os recentes podem ser de outra janela ainda trabalhando."""
    for item in folder.iterdir():
        if not item.name.startswith(prefix) or item.name in keep:
            continue
        try:
            if time.time() - item.stat().st_mtime > ABANDONED:
                shutil.rmtree(item, ignore_errors=True) if item.is_dir() else item.unlink()
        except OSError:
            pass


# yt-dlp


def look_up(stop=None) -> Dict[str, Any]:
    """Pergunta ao PyPI qual é a versão mais nova. Não baixa nem instala."""
    data, limit = bytearray(), 20_000_000
    for block in _stream(PYPI, stop):
        data += block
        if len(data) > limit:
            raise ComponentError("O PyPI respondeu algo inesperado.")
    try:
        answer = json.loads(data)
        version = str(answer["info"]["version"])
        wheel = next(file for file in answer["urls"] if file["packagetype"] == "bdist_wheel" and not file["yanked"])
        found = {"version": version, "url": str(wheel["url"]), "size": int(wheel["size"]),
                 "sha256": str(wheel["digests"]["sha256"])}
    except (ValueError, KeyError, TypeError, StopIteration) as exc:
        raise ComponentError("O PyPI respondeu algo inesperado.") from exc
    if not found["url"].startswith(PYPI_FILES) or not re.fullmatch(r"\d+(\.\d+)+", version) or found["size"] <= 0:
        raise ComponentError("O PyPI indicou um arquivo de origem desconhecida.")
    current = ytdlp_version()
    return {**found, "current": current, "newer": version_numbers(version) > version_numbers(current)}


def update_ytdlp(release: Dict[str, Any], stop=None, publish=lambda text: None) -> str:
    """Baixa, confere e testa a versão mostrada por ``look_up``; só no fim ela passa a valer."""
    base = ytdlp_folder()
    wheel = fetch(release["url"], base, release["size"], release["sha256"], stop, publish)
    folder = None
    try:
        publish("Testando a versão nova…")
        folder = Path(tempfile.mkdtemp(prefix=f"yt-dlp-{release['version']}-", dir=base))
        with zipfile.ZipFile(wheel) as package:
            package.extractall(folder)
        # Sem isto, cada download compilaria o yt-dlp inteiro de novo.
        run_tool([sys.executable, "-m", "compileall", "-q", str(folder / "yt_dlp")], stop, timeout=300)
        env = {**os.environ, "PYTHONPATH": str(folder)}
        lines = run_tool([sys.executable, "-B", "-c", _TRY], stop, env=env, timeout=60, cwd=str(folder)).split("\n")
        if version_numbers(lines[0]) != version_numbers(release["version"]) or not Path(lines[1]).is_relative_to(folder):
            raise ComponentError("O arquivo baixado não contém a versão anunciada. Nada foi alterado.")
        if stop is not None and stop.is_set():
            raise Stopped
        record = ytdlp_record()
        previous = {key: record[key] for key in ("version", "folder")} if ytdlp_dir() else None
        _activate({"version": release["version"], "folder": folder.name, "previous": previous})
    except (ToolError, zipfile.BadZipFile, IndexError) as exc:
        _discard(folder)
        if stop is not None and stop.is_set():
            raise Stopped from exc
        raise ComponentError(f"A versão nova não funcionou neste computador. {exc} A anterior continua em uso.") from exc
    except OSError as exc:
        _discard(folder)
        raise ComponentError(f"Não foi possível gravar a versão nova: {exc.strerror or exc}. "
                             "A anterior continua em uso.") from exc
    except BaseException:
        _discard(folder)
        raise
    finally:
        wheel.unlink(missing_ok=True)
    # A anterior fica: um download em andamento ainda a lê, e é para ela que se volta.
    _sweep(base, "yt-dlp-", {folder.name, (previous or {}).get("folder")})
    return ytdlp_version()


def restore_ytdlp() -> str:
    """Volta à versão usada antes da última atualização, sem precisar da internet."""
    previous = ytdlp_record().get("previous")
    if usable_ytdlp(previous):
        _activate({**previous, "previous": None})
    else:
        assert_write_allowed(ytdlp_folder() / "yt-dlp.json", operation="component_restore").unlink(missing_ok=True)
    return ytdlp_version()


def _discard(folder: Optional[Path]) -> None:
    if folder is not None:
        shutil.rmtree(folder, ignore_errors=True)


def _activate(record: Dict[str, Any]) -> None:
    target = assert_write_allowed(ytdlp_folder() / "yt-dlp.json", operation="component_activate")
    handle, name = tempfile.mkstemp(prefix=PARTIAL, dir=target.parent)
    try:
        with open(handle, "w", encoding="utf-8") as out:
            json.dump(record, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, target)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


# Programas de fora: o aplicativo só diz como atualizar


def how_to_update(name: str) -> str:
    """Quem atualiza cada programa que não pertence ao aplicativo."""
    system = {"win32": "winget upgrade {}", "darwin": "brew upgrade {}"}.get(sys.platform)
    if system is None:
        tool = next((tool for tool in ("apt", "dnf", "pacman", "zypper") if shutil.which(tool)), None)
        system = {"apt": "sudo apt install --only-upgrade {}", "dnf": "sudo dnf upgrade {}",
                  "pacman": "sudo pacman -S {}", "zypper": "sudo zypper update {}"}.get(tool)
    ffmpeg = "ffmpeg"
    if sys.platform == "win32":
        ffmpeg = "Gyan.FFmpeg"
    package = system.format(ffmpeg) if system else "pelo sistema, no pacote ffmpeg"
    return {
        "yt-dlp": "botão “Procurar yt-dlp novo”",
        "FFmpeg": package,
        "FFprobe": "vem junto com o FFmpeg",
        "Whisper": "github.com/ggml-org/whisper.cpp, do mesmo modo em que foi instalado",
        "Modelo do Whisper": "em “Modelos do Whisper”, abaixo",
        "Ollama": "ollama.com/download; para os modelos, ollama pull e o nome",
        "Memória (rag-sqlite)": "na pasta em que o programa foi instalado",
    }.get(name, "")
