"""AI revisions of a transcription: improve, review, approve, reject and return to the original.

The original text never changes. A draft is saved only when the model finishes the whole text.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, Iterable, List, Optional

from app.library import TranscriptionBusyError, improving
from core.ollama_client import OllamaClient
from core.transcript_improver import (
    DEFAULT_MODEL,
    TranscriptImprovementCancelled,
    TranscriptImprover,
    compile_revision,
)
from database import (
    approve_transcription_revision,
    deactivate_transcription_revision,
    ensure_database_ready,
    get_active_transcription_revision,
    get_setting,
    get_transcription,
    get_transcription_revision,
    list_transcription_revisions,
    reject_transcription_revision,
)


class RevisionError(RuntimeError):
    """The action was refused; the message says why, ready to be shown."""


class OllamaUnavailableError(RevisionError):
    """Ollama does not answer, or does not have the chosen model."""


class DraftExistsError(RevisionError):
    """A draft still waits for a decision; `revision` is the newest one."""

    def __init__(self, revision: Dict[str, Any]):
        super().__init__(f"O rascunho nº {revision['revision_number']} ainda espera a sua decisão.")
        self.revision = revision


class DangerousSelectionError(RevisionError):
    """The selection includes a dangerous command and needs its own confirmation."""


class _ConnectionLost(TranscriptImprovementCancelled):
    """Leaves the improver at once: it replaces any other failure with the original text."""


def improvement_model() -> str:
    ensure_database_ready()
    return (get_setting("transcript_improvement_model") or DEFAULT_MODEL).strip()


def overview(transcription_id: int) -> Optional[Dict[str, Any]]:
    """The original text and every revision, newest first. None when the transcription is gone."""
    ensure_database_ready()
    transcription = get_transcription(int(transcription_id))
    if not transcription:
        return None
    return {
        "id": transcription["id"],
        "title": transcription.get("video_title") or "",
        "original": transcription.get("full_text") or "",
        "revisions": list_transcription_revisions(int(transcription_id)),
        "model": improvement_model(),
    }


# --- Improve ---


class _Client:
    """Ollama client whose wait can be interrupted, and that remembers which chunks failed."""

    def __init__(self, client: Any, stopped: Callable[[], bool]):
        self.client, self.stopped = client, stopped
        self.chunk = 0
        self.failed: set = set()
        self.last_error = ""

    def chat_json(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        outcome: Dict[str, Any] = {}

        def call() -> None:
            try:
                outcome["value"] = self.client.chat_json(*args, **kwargs)
            except Exception as exc:
                outcome["error"] = exc

        # The request cannot be aborted. On cancel its answer is ignored, instead of waited for.
        thread = threading.Thread(target=call, name="ollama-request", daemon=True)
        thread.start()
        while thread.is_alive():
            if self.stopped():
                raise TranscriptImprovementCancelled("Aprimoramento cancelado")
            thread.join(0.05)
        error = outcome.get("error")
        if error is None:
            self.failed.discard(self.chunk)
            return outcome["value"]
        self.failed.add(self.chunk)
        self.last_error = str(error)
        if not (self.client.check_connection() or self.client.check_connection()):
            raise _ConnectionLost(self.last_error)
        raise error


def _check_model(client: Any, model: str) -> None:
    if not client.check_connection():
        raise OllamaUnavailableError(
            f"O Ollama não respondeu em {client.url}. Inicie o Ollama e tente de novo."
        )
    wanted = model if ":" in model.rsplit("/", 1)[-1] else f"{model}:latest"
    if wanted not in client.list_models():
        raise OllamaUnavailableError(
            f"O modelo {model} não está instalado no Ollama. Instale com “ollama pull {model}” "
            "ou escolha outro em Configurações."
        )


def improve(
    transcription_id: int,
    *,
    another: bool = False,
    stopped: Callable[[], bool] = lambda: False,
    progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    client: Any = None,
) -> Dict[str, Any]:
    """Create one draft. Raises TranscriptImprovementCancelled, saving nothing, when `stopped`.

    With a draft waiting for a decision, creating one more must be an explicit choice (`another`).
    """
    ensure_database_ready()
    model = improvement_model()
    client = client or OllamaClient(model=model)
    try:
        # The same lock as the old interface and the deletion, across processes.
        with improving(transcription_id, wait=0):
            transcription = get_transcription(int(transcription_id))
            if not transcription:
                raise RevisionError("A transcrição não existe mais.")
            if not another:
                for revision in list_transcription_revisions(int(transcription_id)):
                    if revision["status"] == "draft":
                        raise DraftExistsError(revision)
            _check_model(client, model)
            guarded = _Client(client, stopped)

            def report(payload: Dict[str, Any]) -> None:
                if payload["percent"] < 100:
                    guarded.chunk = payload["chunk"]
                if progress:
                    progress(payload)

            improver = TranscriptImprover(client=guarded, model=model)
            result = improver.improve(
                transcription, progress_callback=report, cancel_check=stopped
            )
            if len(guarded.failed) == result["chunk_count"]:
                raise RevisionError(
                    f"O modelo {model} não devolveu uma resposta válida. Nada foi salvo. {guarded.last_error}"
                )
            if guarded.failed:
                result["usage"]["failed_chunks"] = len(guarded.failed)
            if stopped():
                raise TranscriptImprovementCancelled("Aprimoramento cancelado")
            return improver.persist_draft(int(transcription_id), result)
    except _ConnectionLost as exc:
        raise OllamaUnavailableError(
            f"O Ollama parou de responder. Nada foi salvo. {exc}"
        ) from exc
    except TranscriptionBusyError as exc:
        raise RevisionError("Esta transcrição já está sendo aprimorada em outra janela.") from exc


# --- Review ---


def proposals(revision: Dict[str, Any]) -> List[Dict[str, Any]]:
    return list((revision.get("proposals") or {}).get("proposals") or [])


def selected_proposals(revision: Dict[str, Any]) -> List[str]:
    """The stored decision or, without one, what the improver suggests applying."""
    stored = (revision.get("decisions") or {}).get("selected_proposal_ids")
    if stored is not None:
        return list(stored)
    return [item["id"] for item in proposals(revision) if item.get("selected_by_default")]


def _places(text: str, pieces: Iterable[tuple]) -> Dict[str, tuple]:
    """Where each segment is in the text, in reading order: {segment: (start, length)}."""
    found, position = {}, 0
    for segment_id, piece in pieces:
        start = text.find(piece, position) if piece else -1
        if start >= 0:
            found[segment_id] = (start, len(piece))
            position = start + len(piece)
    return found


def preview(revision: Dict[str, Any], selected: Iterable[str], original: str = "") -> Dict[str, Any]:
    """What approving this selection would save, and where each segment is in both texts."""
    chosen = set(selected)
    bundle = revision.get("proposals") or {}
    compiled = compile_revision(bundle, chosen)
    if not bundle.get("segments"):  # a revision saved without the material to recompile it
        compiled["improved_text"] = revision["improved_text"]
        compiled["study_markdown"] = revision["study_markdown"]
        compiled["improved_segments"] = revision["improved_segments"]
    by_segment: Dict[str, list] = {}
    for item in proposals(revision):
        by_segment.setdefault(item["segment_id"], []).append(item)
    segments = bundle.get("segments") or []
    kept = [
        (item["id"], compile_revision(
            {"segments": [item], "proposals": by_segment.get(item["id"], [])}, chosen)["improved_text"])
        for item in segments
    ]
    return {
        **compiled,
        "dangerous": sum(bool(item.get("dangerous")) for item in proposals(revision) if item["id"] in chosen),
        "original_places": _places(original, ((item["id"], item.get("raw_text") or "") for item in segments)),
        "improved_places": _places(compiled["improved_text"], kept),
    }


def _draft(revision_id: int) -> Dict[str, Any]:
    ensure_database_ready()
    revision = get_transcription_revision(int(revision_id))
    if revision is None:
        raise RevisionError("Esta revisão não existe mais.")
    if revision["status"] != "draft":
        raise RevisionError("Esta revisão já foi aprovada ou rejeitada em outra janela.")
    return revision


def approve(revision_id: int, selected: Iterable[str], *, allow_dangerous: bool = False) -> Dict[str, Any]:
    """Make the draft the text in use, with exactly the selected proposals."""
    revision = _draft(revision_id)
    chosen = set(selected)
    if chosen - {item["id"] for item in proposals(revision)}:
        raise RevisionError("A seleção não corresponde a esta revisão.")
    result = preview(revision, chosen)
    if result["dangerous"] and not allow_dangerous:
        raise DangerousSelectionError("A seleção tem um comando perigoso.")
    if not result["improved_text"].strip():
        raise RevisionError("Com esta seleção o texto ficaria vazio.")
    try:
        return approve_transcription_revision(
            revision["id"],
            **{key: result[key] for key in (
                "improved_text", "improved_segments", "study_markdown", "decisions", "outtakes")},
        )
    except ValueError as exc:
        raise RevisionError(str(exc).replace("draft", "rascunho")) from exc


def reject(revision_id: int) -> Dict[str, Any]:
    revision = _draft(revision_id)
    try:
        return reject_transcription_revision(revision["id"])
    except ValueError as exc:
        raise RevisionError(str(exc).replace("draft", "rascunho")) from exc


def use_original(transcription_id: int) -> bool:
    """Stop using the approved revision, which stays in the history. False when none was in use."""
    ensure_database_ready()
    if get_active_transcription_revision(int(transcription_id)) is None:
        return False
    deactivate_transcription_revision(int(transcription_id))
    return True
