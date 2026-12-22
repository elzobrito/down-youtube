"""Modelos do whisper.cpp: lista, download conferido e remoção protegida. Sem Qt e sem PyTorch.

O aplicativo só grava e apaga em ``<dados>/models``. Modelos de outras pastas podem ser usados, nunca alterados.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from app import components
from app.components import ComponentError, size_text
from app.devices import ToolError, find_program, run_tool
from config import Config, assert_write_allowed
from core.transcriber import Transcriber

SOURCE = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"


@dataclass(frozen=True)
class Offer:
    file: str
    label: str
    size: int
    sha256: str


# Tamanho e SHA-256 publicados no repositório oficial, conferidos em 21/12/2026. Só os que falam português.
CATALOG = (
    Offer("ggml-tiny.bin", "Mínimo", 77691713,
          "be07e048e1e599ad46341c8d2a135645097a538221678b7acdd1b1919c6e1b21"),
    Offer("ggml-base.bin", "Básico", 147951465,
          "60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe"),
    Offer("ggml-small-q5_1.bin", "Pequeno compacto", 190085487,
          "ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb"),
    Offer("ggml-small.bin", "Pequeno", 487601967,
          "1be3a9b2063867b937e64e2ec7483364a79917e157fa98c5d94b5c1fffea987b"),
    Offer("ggml-medium-q5_0.bin", "Médio compacto", 539212467,
          "19fea4b380c3a618ec4723c3eef2eb785ffba0d0538cf43f8f235e7b3b34220f"),
    Offer("ggml-medium.bin", "Médio", 1533763059,
          "6c14d5adee5f86394037b4e4e8b59f1673b6cee10e3cf0b11bbdbee79c156208"),
    Offer("ggml-large-v3-turbo-q5_0.bin", "Grande rápido compacto", 574041195,
          "394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2"),
    Offer("ggml-large-v3-turbo.bin", "Grande rápido", 1624555275,
          "1fc70f774d38eb169993ac391eea357ef47c88757ef72ee5943879b7e8e2bc69"),
    Offer("ggml-large-v3-q5_0.bin", "Grande compacto", 1081140203,
          "d75795ecff3f83b5faa89d1900604ad8c780abd5739fae406de19f23ecd98ad1"),
    Offer("ggml-large-v3.bin", "Grande", 3095033483,
          "64d182b440b98d5203c4f9bd541544d84c605196c4f7b845dfa11fb23594d1e2"),
)


@dataclass(frozen=True)
class Installed:
    file: str
    label: str
    path: str
    size: int
    ours: bool  # na pasta do aplicativo: pode ser removido por ele
    whole: bool  # cabeçalho e, se for do catálogo, tamanho corretos
    used: str = ""  # quem o usa; vazio se ninguém


def _offer(file: str) -> Optional[Offer]:
    return next((offer for offer in CATALOG if offer.file == file), None)


def _same(one: Any, other: Any) -> bool:
    texts = [str(path or "").strip() for path in (one, other)]
    return all(texts) and len({Path(text).expanduser().resolve(strict=False) for text in texts}) == 1


def _describe(path: Path, ours: bool, used: str) -> Installed:
    offer, size = _offer(path.name), path.stat().st_size
    with open(path, "rb") as data:
        whole = data.read(4) == b"lmgg" and (offer is None or offer.size == size)
    return Installed(path.name, offer.label if offer else path.stem, str(path), size, ours, whole, used)


def _waiting_models() -> List[str]:
    """Modelos guardados nos itens que ainda vão rodar, inclusive os que falharam e continuam na fila."""
    from database import _connect, ensure_database_ready

    ensure_database_ready()
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT json_extract(options_json, '$.model_path'), json_extract(options_json, '$.vad_model')
            FROM jobs
            WHERE json_valid(options_json)
              AND (status IN ('draft', 'queued', 'running')
                   OR status = 'failed' AND (batch_id IS NOT NULL OR legacy_queue_id IS NOT NULL))
            """
        ).fetchall()
    finally:
        conn.close()
    return [str(model) for row in rows for model in row if model]


def _claims(values: Dict[str, Any]) -> List[tuple]:
    """(modelo, quem usa): o que está na tela, o que está salvo e o que a fila guardou."""
    from app.settings import get_all_settings

    chosen = [source.get(key) for source in (values, get_all_settings()) for key in ("whisper_model", "whisper_vad_model")]
    return ([(model, "escolhido nas Configurações") for model in chosen]
            + [(model, "usado por um item da fila") for model in _waiting_models()])


def _user_of(path: Path, claims: List[tuple]) -> str:
    return next((user for model, user in claims if _same(path, model)), "")


def installed(values: Dict[str, Any]) -> List[Installed]:
    """Os da pasta do aplicativo e os do catálogo que estiverem ao lado do modelo escolhido."""
    folder, claims = Path(Config().models_dir), _claims(values)
    found = {path: True for path in sorted(folder.glob("*.bin"))} if folder.is_dir() else {}
    text = str(values.get("whisper_model") or "").strip()
    if text:
        chosen = Path(text).expanduser()
        beside = [chosen, *(chosen.parent / offer.file for offer in CATALOG)] if chosen.is_absolute() else [chosen]
        for path in beside:
            if path.is_file() and not any(_same(path, other) for other in found):
                found[path] = False
    rows = []
    for path, ours in found.items():
        try:
            rows.append(_describe(path, ours, _user_of(path, claims)))
        except OSError:  # apagado agora há pouco ou sem permissão de leitura
            pass
    return sorted(rows, key=lambda row: row.size)


def free_space() -> int:
    folder = Path(Config().models_dir)
    return shutil.disk_usage(folder if folder.is_dir() else Path(Config().data_dir)).free


def _load_test(cli: str, model: Path, stop) -> None:
    """Transcreve um instante de silêncio só no processador, para não disputar a placa com a fila."""
    with tempfile.TemporaryDirectory(prefix="modelo_") as folder:
        audio = Path(folder) / "silencio.wav"
        with wave.open(str(audio), "wb") as sound:
            sound.setparams((1, 2, 16000, 0, "NONE", ""))
            sound.writeframes(bytes(48000))
        run_tool([cli, "-ng", "-m", str(model), "-ac", "128", "-bs", "1", "-bo", "1", "-f", str(audio)], stop,
                 env=Transcriber(cli_path=cli)._build_subprocess_env(), timeout=300, cwd=folder)


def download(file: str, values: Dict[str, Any], stop=None, publish=lambda text: None) -> str:
    """Baixa um modelo do catálogo. Só aparece na pasta depois de conferido e carregado pelo whisper-cli."""
    offer = _offer(file)
    if offer is None:
        raise ComponentError("Este modelo não está na lista do aplicativo.")
    cli = find_program(values.get("whisper_cli"))
    if not cli:
        raise ComponentError("Indique antes o whisper-cli em “Programas e modelo”: é com ele que o modelo é testado.")
    target = Path(Config().models_dir) / file

    def refuse_existing():
        # Nunca troca um arquivo: mudaria o modelo de quem já o usa ou de um trabalho na fila.
        if target.exists():
            raise ComponentError(f"O modelo {offer.label} já está instalado." if _describe(target, True, "").whole else
                                 f"Já existe outro arquivo com o nome {file} na pasta de modelos. Remova-o antes.")

    refuse_existing()
    partial = components.fetch(SOURCE + file, target.parent, offer.size, offer.sha256, stop, publish)
    try:
        publish("Testando o modelo…")
        try:
            _load_test(cli, partial, stop)
        except ToolError as exc:
            if stop is not None and stop.is_set():
                raise components.Stopped from exc
            raise ComponentError(f"O whisper-cli não conseguiu usar este modelo. {exc} Nada foi alterado.") from exc
        if stop is not None and stop.is_set():
            raise components.Stopped
        refuse_existing()  # outra janela pode ter terminado antes
        os.replace(partial, target)
    except OSError as exc:
        raise ComponentError(f"Não foi possível gravar o modelo: {exc.strerror or exc}. Nada foi alterado.") from exc
    finally:
        partial.unlink(missing_ok=True)
    return str(target)


def remove(path: str, values: Dict[str, Any]) -> int:
    """Apaga um modelo da pasta do aplicativo que ninguém usa. Devolve o espaço liberado."""
    target, folder = Path(path), Path(Config().models_dir)
    if target.parent.resolve(strict=False) != folder.resolve(strict=False) or target.suffix != ".bin":
        raise ComponentError("Este modelo não está na pasta do aplicativo. Apague-o você mesmo, se quiser.")
    used = _user_of(target, _claims(values))
    if used:
        raise ComponentError(f"Este modelo não pode ser removido: está {used}.")
    try:
        size = target.lstat().st_size
        assert_write_allowed(target.parent, operation="model_remove")
        target.unlink()
    except OSError as exc:
        raise ComponentError(f"Não foi possível remover: {exc.strerror or exc}.") from exc
    return size


__all__ = ["CATALOG", "ComponentError", "Installed", "Offer", "download", "free_space", "installed", "remove", "size_text"]
