"""Revisão por IA sem tela: banco isolado e um Ollama simulado por HTTP."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import sqlite3
import threading
import time

import pytest

MODEL = "phi4-mini:latest"
SPOKEN = ["entao vamos la pessoal", "hum deixa eu ver", "para apagar tudo use rm -rf / no servidor",
          "e a chave privada nunca sai da maquina"]


def correct(text):
    """O que o modelo simulado devolve para uma fala."""
    item = {"corrected_text": text[:1].upper() + text[1:] + ".", "remove_as_outtake": text.startswith("hum"),
            "outtake_reason": "Hesitação." if text.startswith("hum") else ""}
    if "maquina" in text:
        item["corrected_text"] = "E a chave privada nunca sai do computador."
    return item


class Ollama:
    """Servidor local. `gate` segura as respostas; `fail` decide o erro de cada chamada."""

    def __init__(self):
        self.models, self.calls = [MODEL], 0
        self.gate, self.fail = threading.Event(), lambda call: None
        self.gate.set()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, value, status=200):
                body = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def do_GET(self):
                self.answer({"models": [{"name": name} for name in outer.models]})

            def do_POST(self):
                asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.calls += 1
                call = outer.calls
                outer.gate.wait(20)
                error = outer.fail(call)
                if error:
                    self.answer({"error": error}, 500)
                    return
                found = re.findall(r'"id":\s*"([^"]+)"[^{}]*?"text":\s*"([^"]*)"', asked["messages"][-1]["content"])
                items = [{"id": key, "paragraph_break_after": False, "section_title": "", "commands": [],
                          **correct(text)} for key, text in found]
                self.answer({"message": {"content": json.dumps({"segments": items})}, "eval_count": 5})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(.02,), daemon=True).start()

    def close(self):
        self.gate.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def ollama():
    server = Ollama()
    yield server
    server.close()


def add_transcription(spoken=SPOKEN, url="https://example.org/ia", title="Aula de SSH"):
    from database import add_video, save_transcription
    return save_transcription(
        add_video(url, title=title), " ".join(spoken), language="portuguese", model="small",
        segments=[{"start": n * 2, "end": n * 2 + 2, "text": text} for n, text in enumerate(spoken)])


@pytest.fixture
def tid(tmp_path, monkeypatch, ollama):
    from config import Config
    from database import init_database, set_setting
    monkeypatch.setenv("YT_TRANSCRIBER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(Config, "_instance", None)
    init_database()
    monkeypatch.setattr("core.rag_bridge.on_transcription_saved", lambda tid: None)
    set_setting("ollama_url", ollama.url)
    set_setting("transcript_improvement_model", MODEL)
    return add_transcription()


def rows(sql, *params):
    from config import Config
    db = sqlite3.connect(str(Config().db_path), timeout=10)
    try:
        return db.execute(sql, params).fetchall()
    finally:
        db.close()


def effective(tid):
    from database import get_transcription
    return get_transcription(tid)["effective_text"]


def by_kind(revision):
    from app import revisions
    found = {}
    for item in revisions.proposals(revision):
        found.setdefault(item["kind"], []).append(item)
    return found


def test_improving_creates_a_draft_and_changes_nothing_else(tid):
    from app import revisions
    seen = []
    draft = revisions.improve(tid, progress=seen.append)
    assert (draft["status"], draft["is_active"], draft["revision_number"], draft["model"]) == ("draft", 0, 1, MODEL)
    assert seen[0]["percent"] == 0 and seen[-1]["percent"] == 100 and "failed_chunks" not in draft["usage"]
    assert effective(tid) == " ".join(SPOKEN)
    kinds = by_kind(draft)
    assert len(kinds["outtake"]) == 1 and len(kinds["lexical_suggestion"]) == 1
    chosen = revisions.selected_proposals(draft)
    assert kinds["lexical_suggestion"][0]["id"] not in chosen  # palavra trocada só entra por escolha
    assert "computador" not in draft["improved_text"] and "hum" not in draft["improved_text"].lower()


def test_same_transcription_is_not_improved_twice_at_once(tid, ollama):
    from app import library, revisions
    ollama.gate.clear()
    done = []
    first = threading.Thread(target=lambda: done.append(revisions.improve(tid)))
    first.start()
    deadline = time.monotonic() + 10
    while not ollama.calls and time.monotonic() < deadline:
        time.sleep(.01)
    with pytest.raises(revisions.RevisionError, match="outra janela"):
        revisions.improve(tid)
    with pytest.raises(library.TranscriptionBusyError):
        library.delete_version(tid)
    ollama.gate.set()
    first.join(10)
    assert done and rows("SELECT COUNT(*) FROM transcription_revisions") == [(1,)]


def test_existing_draft_is_checked_again_before_calling_the_model(tid, ollama):
    from app import revisions
    first = revisions.improve(tid)
    calls = ollama.calls
    with pytest.raises(revisions.DraftExistsError) as caught:
        revisions.improve(tid)
    assert caught.value.revision["id"] == first["id"] and ollama.calls == calls
    assert revisions.improve(tid, another=True)["revision_number"] == 2


def test_cancel_does_not_wait_for_the_model_and_saves_nothing(tid, ollama):
    from app import library, revisions
    ollama.gate.clear()
    stop, result = threading.Event(), []

    def work():
        try:
            revisions.improve(tid, stopped=stop.is_set)
        except Exception as exc:
            result.append(exc)

    thread = threading.Thread(target=work)
    thread.start()
    while not ollama.calls:
        time.sleep(.01)
    started = time.monotonic()
    stop.set()
    thread.join(10)
    assert time.monotonic() - started < 2  # o modelo ainda não respondeu
    assert isinstance(result[0], revisions.TranscriptImprovementCancelled)
    assert rows("SELECT COUNT(*) FROM transcription_revisions") == [(0,)] and not library.is_improving(tid)


def test_unavailable_ollama_and_missing_model_are_explained(tid, ollama):
    from app import revisions
    from database import set_setting
    ollama.models = ["outro:latest"]
    with pytest.raises(revisions.OllamaUnavailableError, match="ollama pull phi4-mini:latest"):
        revisions.improve(tid)
    ollama.models = [MODEL]
    set_setting("transcript_improvement_model", "phi4-mini")  # sem etiqueta vale :latest
    assert revisions.improve(tid)["model"] == "phi4-mini"
    set_setting("ollama_url", "http://127.0.0.1:9")
    with pytest.raises(revisions.OllamaUnavailableError, match="Inicie o Ollama"):
        revisions.improve(tid, another=True)
    assert rows("SELECT COUNT(*) FROM transcription_revisions") == [(1,)]


LONG = [f"{n} entao falamos disso " + "bem devagar " * 12 for n in range(40)]


def test_model_that_never_answers_well_leaves_no_draft(tid, ollama):
    from app import revisions
    ollama.fail = lambda call: "sem memoria"
    with pytest.raises(revisions.RevisionError, match="Nada foi salvo.*sem memoria"):
        revisions.improve(tid)
    assert rows("SELECT COUNT(*) FROM transcription_revisions") == [(0,)]


def test_some_failed_chunks_are_reported(tid, ollama):
    from app import revisions
    other = add_transcription(LONG, "https://example.org/longa")
    ollama.fail = lambda call: "sem memoria" if call in (1, 2) else None  # as duas tentativas do primeiro trecho
    draft = revisions.improve(other)
    assert draft["chunk_count"] > 1 and draft["usage"]["failed_chunks"] == 1


def test_ollama_closed_midway_leaves_no_draft(tid, ollama, monkeypatch):
    from app import revisions
    from core.ollama_client import OllamaClient
    other = add_transcription(LONG, "https://example.org/longa")
    alive = OllamaClient.check_connection
    monkeypatch.setattr(OllamaClient, "check_connection", lambda self: ollama.calls < 2 and alive(self))
    ollama.fail = lambda call: "encerrando" if call >= 2 else None
    with pytest.raises(revisions.OllamaUnavailableError, match="parou de responder"):
        revisions.improve(other)
    assert ollama.calls == 2 and rows("SELECT COUNT(*) FROM transcription_revisions") == [(0,)]


def test_preview_follows_the_selection_and_finds_each_segment(tid):
    from app import revisions
    draft = revisions.improve(tid)
    original = " ".join(SPOKEN)
    kinds = by_kind(draft)
    word, removed = kinds["lexical_suggestion"][0], kinds["outtake"][0]
    chosen = set(revisions.selected_proposals(draft))
    result = revisions.preview(draft, chosen, original)
    start, size = result["original_places"][removed["segment_id"]]
    assert original[start:start + size] == "hum deixa eu ver" and removed["segment_id"] not in result["improved_places"]
    result = revisions.preview(draft, chosen - {removed["id"]} | {word["id"]}, original)
    start, size = result["improved_places"][word["segment_id"]]
    assert result["improved_text"][start:start + size] == "E a chave privada nunca sai do computador."
    assert "deixa eu ver" in result["improved_text"] and not result["outtakes"]
    assert revisions.preview(draft, [])["improved_text"].replace("\n\n", " ") == original


def test_approving_uses_the_selection_and_dangerous_needs_a_yes(tid):
    from app import revisions
    draft = revisions.improve(tid)
    word = by_kind(draft)["lexical_suggestion"][0]["id"]
    chosen = {*revisions.selected_proposals(draft), word}
    with pytest.raises(revisions.DangerousSelectionError):
        revisions.approve(draft["id"], chosen)
    assert effective(tid) == " ".join(SPOKEN)
    approved = revisions.approve(draft["id"], chosen, allow_dangerous=True)
    assert approved["is_active"] and approved["decisions"]["selected_proposal_ids"] == sorted(chosen)
    assert "computador" in effective(tid) and "hum" not in effective(tid).lower()
    assert rows("SELECT full_text FROM transcriptions") == [(" ".join(SPOKEN),)]
    with pytest.raises(revisions.RevisionError, match="já foi aprovada"):
        revisions.reject(draft["id"])
    with pytest.raises(revisions.RevisionError, match="não corresponde"):
        revisions.approve(revisions.improve(tid)["id"], ["inventada"])


def test_changed_source_refuses_the_approval(tid):
    from app import revisions
    from config import Config
    draft = revisions.improve(tid)
    db = sqlite3.connect(str(Config().db_path))
    with db:
        db.execute("UPDATE transcriptions SET full_text='outro' WHERE id=?", (tid,))
    db.close()
    with pytest.raises(revisions.RevisionError, match="mudou desde a geração do rascunho"):
        revisions.approve(draft["id"], [])


def test_reject_and_return_to_the_original_keep_the_history(tid, monkeypatch):
    from app import revisions
    from database import set_setting
    reindexed = []
    monkeypatch.setattr("core.rag_bridge.on_transcription_saved", reindexed.append)
    set_setting("rag_enabled", "1")
    first = revisions.improve(tid)
    revisions.reject(first["id"])
    assert effective(tid) == " ".join(SPOKEN) and revisions.use_original(tid) is False
    second = revisions.improve(tid)
    revisions.approve(second["id"], revisions.selected_proposals(second), allow_dangerous=True)
    reindexed.clear()
    assert revisions.use_original(tid) is True
    assert effective(tid) == " ".join(SPOKEN) and reindexed == [tid]
    assert rows("SELECT op FROM rag_index_jobs WHERE transcription_id=?", tid)[-1] == ("index",)
    assert [(r["revision_number"], r["status"], r["is_active"]) for r in revisions.overview(tid)["revisions"]] == [
        (2, "approved", 0), (1, "rejected", 0)]
    assert revisions.overview(999) is None
