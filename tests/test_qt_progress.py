"""Leitura do progresso e cartão de andamento."""

import pytest

from test_qt_shell import qt_app

pytest.importorskip("PySide6", reason="Interface Qt opcional requer PySide6-Essentials")

from gui_qt.models.job_progress import read  # noqa: E402


def stages(progress):
    return {code: state for code, _, state in progress.stages}


def job(**by_stage):
    return {"by_stage": by_stage}


def test_nothing_published_yet_shows_activity_without_number():
    view = read(None)
    assert set(stages(view).values()) == {"pending"} and view.percent is None and view.stats == []


def test_streaming_shows_the_download_measure_and_live_speed():
    data = job(
        pipeline_mode={"mode": "streaming", "visible_stages": ["download", "conversion", "transcription"]},
        download={"percent": 42, "speed": "1.2MiB/s", "eta": "00:08", "downloaded_mb": 4.2, "total_mb": 10,
                  "sample_at": 100},
        conversion={"percent": 0, "indeterminate": True, "speed": "3x"},
        stats={"downloaded_bytes": 4404019, "generated_bytes": 0})
    view = read(data, now=101, elapsed=65, cpu=(31.4, 2))
    assert stages(view) == {"download": "active", "conversion": "active", "transcription": "pending"}
    assert view.percent == 42 and view.message == "4,2 MB de 10,0 MB · faltam 00:08"
    stats = dict(view.stats)
    assert stats["Tempo"] == "01:05" and stats["Rede"] == "1.2MiB/s" and stats["Baixado"] == "4,2 MB"
    assert stats["CPU"] == "31%"
    # Medida antiga não vira velocidade atual.
    assert "Rede" not in dict(read(data, now=110).stats)
    assert "CPU" not in dict(read(data, now=101, running=False, cpu=(31, 2)).stats)


def test_transcription_without_duration_has_no_percent():
    view = read(job(conversion={"percent": 100}, transcription={"indeterminate": True, "percent": 0, "words": 12}))
    assert view.percent is None and view.message == "12 palavras"
    assert stages(view) == {"conversion": "done", "transcription": "active"}


def test_previous_item_does_not_leak_into_the_current_one():
    view = read(job(stats={"item_index": 2}, download={"item_index": 1, "percent": 100},
                    conversion={"item_index": 2, "percent": 10}))
    assert stages(view) == {"conversion": "active"} and view.percent == 10


def test_failure_mode_and_technical_details():
    view = read(job(pipeline_mode={"mode": "video", "visible_stages": ["download"]},
                    download={"failed": True, "percent": 30, "message": "Falhou"},
                    nerd_download={"format": "137+140", "codec": "N/A", "cookies": True},
                    nerd_filesystem={"output_dir": "/tmp/x"}))
    assert stages(view) == {"download": "failed"} and view.percent == 30 and "Falhou" in view.message
    assert [name for name, _ in view.details] == ["Modo", "Download", "Arquivos"]
    assert dict(view.details)["Download"] == [("Formato", "137+140"), ("Cookies", "em uso")]


def test_conversion_job_uses_its_own_stage():
    view = read({"stage": "convert", "percent": 55.0})
    assert view.stages == [("convert", "Conversão", "active")] and view.percent == 55


def test_card_renders_progress_and_escapes_content(qt_app):
    from gui_qt.widgets.job_card import JobCard
    card = JobCard()
    card.set_colors("#006a55", "#465e64", "#a32729", False)
    card.resize(600, 300)
    card.show()
    card.show_progress(read(job(download={"percent": 40})))
    assert card.bar.maximum() == 100 and card.bar.value() == 40
    assert "Download em andamento" in card.stages.accessibleName()
    card.show_progress(read(job(transcription={"indeterminate": True},
                                nerd_download={"format": "<b>x</b>"})))
    assert card.bar.maximum() == 0 and "&lt;b&gt;" in card.technical.text()
    card.show_progress(read(job(conversion={"percent": 100})), running=False)
    assert card.bar.value() == card.bar.maximum() == 100
    card.set_title("<b>título</b> " * 40)
    assert "…" in card.title.text() and card.title.toolTip().startswith("<b>")
    assert card.details.isHidden()
    card.toggle.click()
    assert card.details.isVisible() and card.toggle.text() == "Ocultar detalhes técnicos"
    card.close()
