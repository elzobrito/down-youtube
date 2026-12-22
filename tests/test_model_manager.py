"""Modelos do whisper.cpp: espaço conferido, carregamento testado e modelo em uso protegido."""

import hashlib
import json
import shutil
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import components, jobs, models_manager, queue
from app.models_manager import ComponentError, Offer
from test_component_updates import iso_opts, page, site

try:
    from test_qt_settings import dialog
    from test_qt_shell import qt_app, until, window_factory
except pytest.skip.Exception:
    pass

GOOD, BAD = b"lmgg" + bytes(300_000), b"lmgg estragado" + bytes(1000)
WHISPER = """#!%s
import json, os, sys
args = sys.argv[1:]
if args == ["-h"]:
    print("  -ng,       --no-gpu     [false  ] disable GPU")
    sys.exit()
open(os.path.dirname(os.path.abspath(__file__)) + "/calls.jsonl", "a").write(json.dumps(args) + "\\n")
data = open(args[args.index("-m") + 1], "rb").read()
if not data.startswith(b"lmgg") or b"estragado" in data:
    print("error: failed to initialize whisper context")
    sys.exit(3)
"""


@pytest.fixture
def cli(tmp_path):
    path = tmp_path / "bin" / "whisper-cli"
    path.parent.mkdir()
    path.write_text(WHISPER % sys.executable, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def shop(iso_opts, site, monkeypatch):
    offers = tuple(Offer(file, label, len(body), hashlib.sha256(body).hexdigest())
                   for file, label, body in (("ggml-tiny.bin", "Mínimo", GOOD), ("ggml-base.bin", "Básico", BAD)))
    monkeypatch.setattr(models_manager, "CATALOG", offers)
    monkeypatch.setattr(models_manager, "SOURCE", site.url)
    site.files.update({"/ggml-tiny.bin": GOOD, "/ggml-base.bin": BAD})
    return site


def folder():
    from config import Config
    return Path(Config().models_dir)


def leftovers():
    return sorted(item.name for item in folder().iterdir()) if folder().is_dir() else []


def put(name="ggml-tiny.bin", data=GOOD, where=None):
    where = where or folder()
    where.mkdir(parents=True, exist_ok=True)
    (where / name).write_bytes(data)
    return str(where / name)


def test_catalog_has_one_official_checksum_per_model():
    assert len({offer.file for offer in models_manager.CATALOG}) == len(models_manager.CATALOG) >= 5
    assert all(len(offer.sha256) == 64 and offer.size > 50_000_000 for offer in models_manager.CATALOG)
    assert models_manager.SOURCE.startswith("https://huggingface.co/ggerganov/whisper.cpp/")


def test_model_appears_only_after_being_checked_and_loaded(shop, cli, monkeypatch):
    seen = []
    real = models_manager._load_test
    monkeypatch.setattr(models_manager, "_load_test", lambda c, model, s: (seen.append(leftovers()), real(c, model, s)))
    path = models_manager.download("ggml-tiny.bin", {"whisper_cli": cli})
    assert Path(path) == folder() / "ggml-tiny.bin" and Path(path).read_bytes() == GOOD
    assert "ggml-tiny.bin" not in seen[0] and leftovers() == ["ggml-tiny.bin"]
    (call,) = [json.loads(line) for line in (Path(cli).parent / "calls.jsonl").read_text().splitlines()]
    assert "-ng" in call  # não disputa a placa com a fila
    with pytest.raises(ComponentError, match="já está instalado"):
        models_manager.download("ggml-tiny.bin", {"whisper_cli": cli})
    assert shop.asked == ["/ggml-tiny.bin"]


def test_refused_before_downloading(shop, cli, monkeypatch):
    with pytest.raises(ComponentError, match="whisper-cli"):
        models_manager.download("ggml-tiny.bin", {"whisper_cli": "/nao/existe"})
    with pytest.raises(ComponentError, match="lista"):
        models_manager.download("../fora.bin", {"whisper_cli": cli})
    mine = put(data=b"lmgg feito por mim")
    with pytest.raises(ComponentError, match="outro arquivo"):
        models_manager.download("ggml-tiny.bin", {"whisper_cli": cli})
    assert Path(mine).read_bytes() == b"lmgg feito por mim"
    Path(mine).unlink()
    monkeypatch.setattr(components.shutil, "disk_usage", lambda _: SimpleNamespace(free=len(GOOD) + 10))
    with pytest.raises(ComponentError, match="Falta espaço"):
        models_manager.download("ggml-tiny.bin", {"whisper_cli": cli})
    assert shop.asked == [] and leftovers() == []


def test_altered_incompatible_or_interrupted_download_leaves_nothing(shop, cli):
    shop.files["/ggml-tiny.bin"] = GOOD[:-1] + b"x"
    with pytest.raises(ComponentError, match="não é o original"):
        models_manager.download("ggml-tiny.bin", {"whisper_cli": cli})
    with pytest.raises(ComponentError, match="não conseguiu usar"):
        models_manager.download("ggml-base.bin", {"whisper_cli": cli})
    shop.hold = threading.Event()
    shop.half.clear()
    stop = threading.Event()
    threading.Thread(target=lambda: (shop.half.wait(10), stop.set()), daemon=True).start()
    with pytest.raises(components.Stopped):
        models_manager.download("ggml-tiny.bin", {"whisper_cli": cli}, stop)
    assert leftovers() == []


def test_model_in_use_cannot_be_removed(shop, tmp_path):
    from app import settings
    from database import update_job_fields

    path = put()
    with pytest.raises(ComponentError, match="Configurações"):
        models_manager.remove(path, {"whisper_model": path})  # escolhido na tela, ainda não salvo
    with pytest.raises(ComponentError, match="Configurações"):
        models_manager.remove(path, {"whisper_vad_model": f"{folder()}/../models/ggml-tiny.bin"})
    settings.save_settings({"whisper_model": path})
    with pytest.raises(ComponentError, match="Configurações"):
        models_manager.remove(path, {"whisper_model": ""})
    settings.save_settings({"whisper_model": ""})
    item = queue.add_item(str(tmp_path / "fala.wav"), options={"model_path": path})
    for status in ("draft", "queued", "running"):
        update_job_fields(item, status=status)
        with pytest.raises(ComponentError, match="fila"):
            models_manager.remove(path, {})
    update_job_fields(item, status="done")
    outside = put(where=tmp_path / "meus")
    with pytest.raises(ComponentError, match="não está na pasta"):
        models_manager.remove(outside, {})
    assert Path(outside).exists() and Path(path).exists()
    assert models_manager.remove(path, {}) == len(GOOD) and leftovers() == []


def test_failed_item_that_can_still_be_retried_protects_its_model(shop, tmp_path):
    from database import update_job_fields

    path = put()
    (item, *_) = queue.add_items([str(tmp_path / "a.wav")], options={"model_path": path}, status="queued",
                                 batch_id="lote", batch_title="Lote")
    update_job_fields(item, status="failed")
    assert item in {row.id for row in queue.queue_view()}
    with pytest.raises(ComponentError, match="fila"):
        models_manager.remove(path, {})


def test_list_tells_place_use_and_damage(shop, tmp_path):
    put()
    put("ggml-base.bin", b"lmgg cortado")
    put("meu.bin", b"lmgg" + bytes(5))
    mine = put(where=tmp_path / "meus")
    put("outro.bin", where=tmp_path / "meus")  # fora do catálogo e fora da pasta: não é da conta do aplicativo
    rows = {row.path: row for row in models_manager.installed({"whisper_model": mine})}
    assert len(rows) == 4
    assert not rows[mine].ours and rows[mine].used and rows[mine].whole
    assert rows[str(folder() / "ggml-tiny.bin")].ours and not rows[str(folder() / "ggml-tiny.bin")].used
    assert not rows[str(folder() / "ggml-base.bin")].whole and rows[str(folder() / "meu.bin")].whole


def test_card_downloads_uses_and_removes_only_on_click(shop, cli, page):
    card = page.models
    until(lambda: "Espaço livre" in card.about.text())
    assert shop.asked == [] and card.rows == [] and card.offers.count() == 2
    page.fields["whisper_cli"].setText(cli)
    card.offers.setCurrentIndex(card.offers.findData("ggml-tiny.bin"))
    card.get.click()
    until(card.get.isEnabled, 20)
    assert card.notice.property("level") == "success", card.notice.text()
    until(lambda: card.rows)
    path = str(folder() / "ggml-tiny.bin")
    model, (use, remove) = card.rows[0]
    assert (model.path, use.text(), remove.text()) == (path, "Usar", "Remover")
    use.click()
    assert page.fields["whisper_model"].text() == path and page.save_button.isEnabled()
    until(lambda: card.rows[0][1] == [])  # em uso: nem usar de novo, nem remover
    page.fields["whisper_model"].setText("/outro/modelo.bin")
    card.refresh()
    until(lambda: len(card.rows[0][1]) == 2)
    card.rows[0][1][1].click()
    dialog(page, "Remover")
    until(lambda: card.rows == [])
    assert leftovers() == [] and "Espaço liberado" in card.notice.text()


def test_card_can_stop_the_download(shop, cli, page):
    card = page.models
    until(lambda: "Espaço livre" in card.about.text())
    page.fields["whisper_cli"].setText(cli)
    shop.hold = threading.Event()
    card.offers.setCurrentIndex(card.offers.findData("ggml-tiny.bin"))
    card.get.click()
    until(shop.half.is_set)
    card.stop.click()
    until(card.get.isEnabled)
    assert "Nada foi alterado" in card.notice.text() and leftovers() == [] and card.stop.isHidden()


def test_cards_fit_the_smallest_window(shop, page):
    put()
    page.models.refresh()
    until(lambda: page.models.rows)
    card = page.diagnostics
    for button in (card.update_button, card.restore, card.stop, page.models.stop):
        button.show()
    page.window_.resize(page.window_.minimumSize())
    until(lambda: page.window_.width() == page.window_.minimumWidth())
    until(lambda: page.scroll.widget().width() <= page.scroll.viewport().width())
