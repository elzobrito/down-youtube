"""Legendas buscadas para uma transcrição já guardada (QT-15), sem interface e sem rede."""

import io
import json
import sys
from types import SimpleNamespace

import pytest

from app import captions, library
from app.captions import CaptionFetchOutcome, CaptionResult, CaptionUnavailableError, add_caption_version
from app.comparison import open_comparison
from core.captions import select_best_language_key

SPEECH = [{"start": 0.0, "end": 2.0, "text": "olá a todos"}, {"start": 2.0, "end": 4.0, "text": "vamos lá"}]


@pytest.fixture
def stored(tmp_path, monkeypatch):
    from config import DATA_DIR_ENV_VAR, Config
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(tmp_path))
    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)
    from database import add_video, init_database, save_transcription
    Config._instance = None
    init_database()
    yield save_transcription(add_video("https://example.org/v", title="Aula"), "ola a todos vamos la",
                             language="portuguese")
    Config._instance = None


def rows(sql, *values):
    from database import _connect
    conn = _connect()
    try:
        return conn.execute(sql, values).fetchall()
    finally:
        conn.close()


def site(tracks, spoken="pt", **outcome):
    """tracks: {idioma: segmentos}. Guarda os idiomas pedidos em `asked`."""
    asked = []

    def fetcher(url, *, requested_language, allow_author, allow_auto, **_):
        assert allow_author != allow_auto
        asked.append(requested_language)
        info = {"id": "v", "language": spoken}
        language = next((key for key in tracks if captions.language_matches(requested_language, key)), None)
        if language is None:
            return CaptionFetchOutcome(video_info=info, reason="Nenhuma legenda.", **outcome)
        kind = "caption_author" if allow_author else "caption_auto"
        text = " ".join(part["text"] for part in tracks[language])
        return CaptionFetchOutcome(CaptionResult(kind, language, text, tracks[language], info), info)

    fetcher.asked = asked
    return fetcher


def test_a_caption_becomes_another_version_and_the_one_in_use_stays(stored):
    jobs = rows("SELECT * FROM rag_index_jobs")
    found = add_caption_version(stored, "caption_auto", fetcher=site({"pt": SPEECH}))
    assert found["created"]
    versions = library.list_video_versions(transcription_id=stored)
    assert [(v["id"], v["source_kind"], v["is_effective"]) for v in versions] == [
        (stored, "whisper", 1), (found["id"], "caption_auto", 0)]
    assert library.get_transcription_detail(found["id"])["segments"] == SPEECH
    assert [item["id"] for item in library.list_transcriptions()] == [stored]
    assert rows("SELECT * FROM rag_index_jobs") == jobs
    # Pedir de novo, inclusive a partir da própria legenda, não duplica.
    for tid in (stored, found["id"]):
        again = add_caption_version(tid, "caption_auto", fetcher=site({"pt": SPEECH}))
        assert again == {**found, "created": False}
    library.switch_active_version(found["id"])
    assert [item["id"] for item in library.list_transcriptions()] == [found["id"]]


@pytest.mark.parametrize("absent", [True, False])
def test_without_a_caption_nothing_changes_and_the_reason_is_told_apart(stored, absent):
    before = rows("SELECT * FROM transcriptions")
    fetcher = site({}, absent=absent)
    with pytest.raises(CaptionUnavailableError) as error:
        add_caption_version(stored, "caption_author", fetcher=fetcher)
    assert error.value.absent is absent and rows("SELECT * FROM transcriptions") == before
    assert fetcher.asked == (["pt"] if absent else ["pt", "auto"])


def test_the_language_of_the_text_comes_first_and_then_the_spoken_one(stored):
    fetcher = site({"en": SPEECH}, spoken="en")
    found = add_caption_version(stored, "caption_author", fetcher=fetcher)
    detail = library.get_transcription_detail(found["id"])
    assert fetcher.asked == ["pt", "en"] and (detail["language"], detail["source_language"]) == ("en", "en")


def test_a_machine_translation_keeps_the_spoken_language(stored):
    found = add_caption_version(stored, "caption_auto", fetcher=site({"pt": SPEECH, "en": SPEECH}, spoken="en-US"))
    detail = library.get_transcription_detail(found["id"])
    assert (detail["language"], detail["source_language"]) == ("pt", "en-us")


def test_cancelling_stores_nothing(stored):
    before = rows("SELECT * FROM transcriptions")
    assert add_caption_version(stored, "caption_auto", fetcher=site({"pt": SPEECH}), cancel_check=lambda: True) is None
    assert rows("SELECT * FROM transcriptions") == before


def test_a_local_file_has_no_caption_and_a_deleted_text_gets_none(stored):
    from database import _connect, add_video, save_transcription
    local = save_transcription(add_video("/tmp/aula.mp4", title="Aula"), "texto")
    with pytest.raises(CaptionUnavailableError):
        add_caption_version(local, "caption_auto", fetcher=lambda *a, **k: 1 / 0)

    def deleted_meanwhile(*args, **kwargs):
        library.delete_version(stored)
        return site({"pt": SPEECH})(*args, **kwargs)

    with pytest.raises(ValueError):
        add_caption_version(stored, "caption_auto", fetcher=deleted_meanwhile)
    assert rows("SELECT id FROM transcriptions") == [(local,)]


def test_the_pair_to_compare_can_be_chosen(stored):
    author = add_caption_version(stored, "caption_author", fetcher=site({"pt": SPEECH}))["id"]
    auto = add_caption_version(stored, "caption_auto", fetcher=site({"pt": SPEECH}))["id"]

    def pair(*ids):
        return [version["id"] for version in open_comparison(*ids)["versions"]]

    assert pair(author) == [stored, author] and pair(auto) == [stored, auto]
    assert pair(stored, author) == [stored, author] and pair(stored, auto) == [stored, auto]
    library.delete_version(auto)
    assert open_comparison(stored, auto) is None


def test_what_the_site_heard_comes_before_translations():
    keys = ["en-orig", "en", "pt", "pt-PT", "pt-orig"]
    assert select_best_language_key(keys, "pt")[0] == select_best_language_key(keys, "pt-br")[0] == "pt-orig"
    assert select_best_language_key(keys, "en")[0] == "en-orig"
    assert select_best_language_key(["pt-PT", "pt", "en"], "pt")[0] == "pt"
    assert select_best_language_key(["en", "pt-br"], "auto")[0] == "pt-br"


def ask_site(monkeypatch, info, language, refuse=()):
    import yt_dlp

    from core import download_process

    class Ydl:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def extract_info(self, url, download=False):
            return {"id": "a", "title": "Aula", **info}

        def urlopen(self, request):
            if request.url in refuse:
                raise OSError("429")
            return io.BytesIO(request.url.encode())

    monkeypatch.setattr(yt_dlp, "YoutubeDL", Ydl)
    sent = []
    monkeypatch.setattr(download_process, "_child_emit", sent.append)
    request = {"op": "fetch_captions", "url": "http://x", "ydl_opts": {"caption_requested_language": language}}
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(request).encode() + b"\n")))
    monkeypatch.setattr(download_process, "_start_parent_death_watcher", lambda: None)
    assert download_process._child_main() == 0
    return sent[-1]["info"]


def tracks(*languages):
    return {language: [{"ext": "vtt", "url": f"http://x/{language}"}] for language in languages}


def test_without_a_language_the_automatic_caption_is_the_spoken_one(monkeypatch):
    found = ask_site(monkeypatch, {"language": "en", "automatic_captions": tracks("pt", "en", "en-orig")}, "auto")
    assert found["candidates"][0]["language"] == "en-orig"


def test_a_refused_caption_is_not_a_missing_one(monkeypatch):
    refused = ask_site(monkeypatch, {"automatic_captions": tracks("pt")}, "pt", refuse=("http://x/pt",))
    assert refused["tracks"] and not refused["candidates"] and "não a entregou" in refused["reason"]
    assert ask_site(monkeypatch, {"subtitles": tracks("live_chat")}, "pt")["tracks"] is False


def test_paragraphs_keep_every_word():
    cues = [{"start": n, "end": n + 1, "text": f"palavra {n}" + ("." if n % 9 == 0 else "")} for n in range(400)]
    cues += [{"start": 500, "end": 501, "text": "depois da pausa"}]
    text = captions.paragraphs(cues)
    assert text.split() == " ".join(cue["text"] for cue in cues).split()
    blocks = text.split("\n\n")
    assert blocks[-1] == "depois da pausa" and len(blocks) > 4 and max(len(b.split()) for b in blocks) <= 142
    assert captions.paragraphs([]) == ""
