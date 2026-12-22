"""Opções avançadas do conversor (QT-05D; K-03, K-04): FFmpeg, FFprobe, banco e executor reais em pasta isolada."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import core.media_converter as mc
from app import conversion, jobs
from app.job_options import JobOptionsError
from test_media_conversion import _sha256, iso_conv

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requer FFmpeg")
ALL = set(mc.VIDEO_QUALITY) | {"aac", "libmp3lame", "libopus", "ac3", "flac", "pcm_s16le"}


def ff(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)], check=True)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    folder = tmp_path_factory.mktemp("avancado")
    (folder / "s.srt").write_text(
        "1\n00:00:00,100 --> 00:00:00,800\nolá\n\n2\n00:00:01,000 --> 00:00:01,900\nmundo\n", encoding="utf-8")
    video = ("-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=2")
    stereo = ("-f", "lavfi", "-i", "sine=d=2,volume=-10dB,aformat=channel_layouts=stereo")
    codecs = ("-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac")
    ff(*video, *stereo, "-f", "lavfi", "-i", "sine=f=900:d=2", "-i", folder / "s.srt",
       "-map", "0", "-map", "1", "-map", "2", "-map", "3", *codecs, "-c:s", "srt",
       "-metadata:s:a:1", "language=eng", "-metadata:s:s:0", "language=por", folder / "aula.mkv")
    ff("-f", "lavfi", "-i", "testsrc2=s=90x160:r=10:d=1", *codecs, folder / "retrato.mp4")
    ff("-f", "lavfi", "-i", "anullsrc=d=1", folder / "mudo.wav")
    # Baixo, com estalos perto do máximo: um ganho só passaria do limite.
    ff("-f", "lavfi", "-i", "anoisesrc=d=8:c=pink:a=0.05:r=44100:seed=3", "-f", "lavfi", "-i",
       "aevalsrc='if(lt(mod(t,3),0.004),0.85*sin(2*PI*900*t),0)':d=8:s=44100",
       "-filter_complex", "amix=2:normalize=0", folder / "picos.wav")
    return folder


def convert(iso, source, profile, advanced, **options):
    job = conversion.enqueue_conversion(source, options={
        "profile": profile, "output_dir": str(iso / "saida"), "allow_reencode": True,
        "confirm_discard_streams": True, "advanced": advanced, **options})
    return jobs.wait_job(job, timeout=60)


def finished(iso, source, profile, advanced, **options):
    """(FFprobe da saída, detalhes) de uma conversão que tem de dar certo."""
    job = convert(iso, source, profile, advanced, **options)
    assert job.status == "done", job.error_message
    return mc.probe_media(job.results[0]["output_file"]), job.results[0]["details"]


def plan(source, profile, advanced, encoders=ALL, **options):
    return mc.plan_conversion(
        mc.probe_media(source),
        {"profile": profile, "allow_reencode": True, "confirm_discard_streams": True, "advanced": advanced, **options},
        available_encoders=encoders)


def log(job_id):
    from database import get_connection
    with get_connection() as conn:
        return "\n".join(str(tuple(row)) for row in conn.execute("SELECT * FROM job_logs WHERE job_id = ?", (job_id,)))


# Opções


def test_options_are_checked_and_defaults_are_not_stored(iso_conv, media):
    tidy = conversion.validate_advanced_options
    assert tidy({"tracks": "first", "hwaccel": "off", "subtitles": "copy", "normalize": "off", "fps": None}) == {}
    assert tidy({"fps": 30, "quality": "high"}) == {"fps": 30, "quality": "high"}
    for wrong in ({"crf": 18}, {"fps": 0}, {"fps": True}, {"max_height": "720"}, {"channels": 6}, {"normalize": 3},
                  {"hwaccel": "cuda"}, {"audio_bitrate": 9999}, {"quality": "high", "video_bitrate": 1000}):
        with pytest.raises(JobOptionsError):
            tidy(wrong)
        with pytest.raises(JobOptionsError):
            conversion.enqueue_conversion(media / "aula.mkv", options={"profile": "mp4", "advanced": wrong})
    job = conversion.enqueue_conversion(
        media / "aula.mkv", auto_start=False,
        options={"profile": "mp4", "output_dir": str(iso_conv[1] / "saida"), "advanced": {"fps": 30, "hwaccel": "off"}})
    assert jobs.get_job(job).options["advanced"] == {"fps": 30}


@pytest.mark.parametrize("profile, advanced, words", [
    ("remux", {"fps": 30, "normalize": -16}, "Trocar só o contêiner.*quadros por segundo, volume"),
    ("mp3", {"max_height": 480}, "MP3 só tem áudio.*resolução"),
    ("m4a", {"audio_codec": "aac"}, "já define o codec"),
    ("webm", {"video_codec": "h264"}, "WEBM não aceita H.264. Use VP9, AV1"),
    ("webm", {"audio_codec": "aac"}, "WEBM não aceita AAC. Use Opus"),
    ("flac", {"audio_bitrate": 128}, "FLAC não perde qualidade"),
    ("mp3", {"sample_rate": 96000}, "MP3 não aceita 96000 Hz"),
    ("webm", {"channels": 1, "audio_bitrate": 320}, "Opus vai até 256 kbps"),
    ("mp3", {"tracks": "all"}, "uma faixa de áudio só"),
    ("mp4", {"video_codec": "h264", "hwaccel": "hevc_nvenc"}, "não produz H.264"),
])
def test_incompatible_options_are_explained(media, profile, advanced, words):
    with pytest.raises(mc.ConversionCompatibilityError, match=words):
        plan(media / "aula.mkv", profile, advanced)


def test_only_what_changes_is_encoded(media):
    found = plan(media / "aula.mkv", "mkv", {"channels": 1})
    assert (found["video_encoder"], found["audio_encoder"], found["operation"]) == ("copy", "aac", "transcode")
    found = plan(media / "aula.mkv", "mkv", {"max_height": 180})
    assert (found["video_encoder"], found["audio_encoder"]) == ("libx264", "copy")
    found = plan(media / "aula.mkv", "mkv", {"max_height": 1080, "channels": 2, "hwaccel": "auto"})
    assert found["uses_copy"] and found["operation"] == "remux" and len(found["option_notes"]) == 2
    with pytest.raises(mc.ReencodeRequiredError, match="os quadros por segundo"):
        plan(media / "aula.mkv", "mkv", {"fps": 30}, allow_reencode=False)


def test_odd_size_is_explained_or_solved_by_the_resolution(media):
    probe = mc.probe_media(media / "aula.mkv")
    probe["video_streams"][0].update(display_width=641, display_height=361)
    options = {"profile": "mkv", "allow_reencode": True, "confirm_discard_streams": True}
    with pytest.raises(mc.ConversionCompatibilityError, match="ímpares"):
        mc.plan_conversion(probe, {**options, "advanced": {"quality": "low"}}, available_encoders=ALL)
    for advanced in ({"max_height": 240}, {"video_codec": "vp9"}):
        assert mc.plan_conversion(probe, {**options, "advanced": advanced}, available_encoders=ALL)


# Conversões reais


def test_video_options_reach_the_file(iso_conv, media):
    before = _sha256(media / "aula.mkv")
    probe, details = finished(iso_conv[1], media / "aula.mkv", "mp4", {"max_height": 180, "fps": 30, "quality": "low"})
    video, = probe["video_streams"]
    assert (video["codec_name"], video["width"], video["height"], video["avg_fps"]) == ("h264", 320, 180, 30)
    assert details["video_encoder"] == "libx264" and details["advanced"]["quality"] == "low"
    assert _sha256(media / "aula.mkv") == before
    probe, _ = finished(iso_conv[1], media / "retrato.mp4", "mp4", {"max_height": 120})
    assert (probe["video_streams"][0]["width"], probe["video_streams"][0]["height"]) == (90, 160)  # já cabe em pé


@pytest.mark.parametrize("profile, codec, encoder", [
    ("mp4", "hevc", "libx265"), ("webm", "av1", "libsvtav1"), ("mkv", "vp9", "libvpx-vp9")])
def test_each_codec_and_the_encoder_really_used(iso_conv, media, profile, codec, encoder):
    if encoder not in mc.detect_encoders():
        pytest.skip(f"FFmpeg sem {encoder}")
    probe, details = finished(iso_conv[1], media / "aula.mkv", profile, {"video_codec": codec, "max_height": 180})
    assert probe["video_streams"][0]["codec_name"] == codec and details["video_encoder"] == encoder


def test_quality_and_bitrate_are_the_arguments_of_the_encoder():
    for encoder, (option, *levels) in mc.VIDEO_QUALITY.items():
        for level, value in zip(mc.QUALITY_LEVELS, levels):
            args = mc.video_encoder_args(encoder, quality=level)
            assert args[args.index(f"-{option}:v:0") + 1] == str(value)
        fixed = mc.video_encoder_args(encoder, bitrate_kbps=2500)
        assert "2500k" in fixed and f"-{option}:v:0" not in fixed


def test_audio_options_and_all_tracks_reach_the_file(iso_conv, media):
    probe, _ = finished(iso_conv[1], media / "aula.mkv", "mp4", {
        "tracks": "all", "audio_codec": "mp3", "audio_bitrate": 96, "channels": 1, "sample_rate": 32000})
    assert [(a["codec_name"], a["channels"], a["sample_rate"]) for a in probe["audio_streams"]] == [("mp3", 1, 32000)] * 2
    probe, _ = finished(iso_conv[1], media / "aula.mkv", "mp3", {"audio_bitrate": 64}, audio_stream_index=1)
    assert probe["audio_streams"][0]["channels"] == 1  # a segunda faixa é mono


@pytest.mark.parametrize("name, profile, target", [("aula.mkv", "mkv", -23), ("aula.mkv", "mp3", -14), ("picos.wav", "flac", -16)])
def test_volume_reaches_the_target_measured_in_the_file(iso_conv, media, name, profile, target):
    probe, details = finished(iso_conv[1], media / name, profile, {"normalize": target})
    (before, after), = details["loudness"]
    assert abs(before - target) > 2 and abs(after - target) <= 1
    if profile == "mkv":
        assert details["video_encoder"] is None and details["video_codec"] == "h264"  # só o áudio muda


def test_chosen_rate_holds_for_variable_video_and_volume_for_surround(iso_conv, media):
    """O Matroska declara 30 mesmo com quadros faltando; o MP3 mistura o 5.1 em estéreo."""
    source = iso_conv[1] / "variavel.mkv"
    ff("-f", "lavfi", "-i", "testsrc2=s=160x90:r=30:d=3", "-f", "lavfi", "-i",
       "aevalsrc=" + "|".join(f"0.03*sin({f}*2*PI*t)" for f in (300, 410, 520, 50, 730, 840)) + ":c=5.1:d=3", "-vf", "select='not(between(mod(n,7),2,4))'",
       "-fps_mode", "vfr", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "ac3", source)
    probe, _ = finished(iso_conv[1], source, "mp4", {"fps": 30})
    assert abs(probe["video_streams"][0]["avg_fps"] - 30) < 0.5
    _, details = finished(iso_conv[1], source, "mp3", {"normalize": -16})
    assert abs(details["loudness"][0][1] + 16) < 0.7  # o LAME abaixa 0,45 por conta própria


def test_silence_has_no_volume_to_change(iso_conv, media):
    _, details = finished(iso_conv[1], media / "mudo.wav", "mp3", {"normalize": -16})
    assert details["loudness"] == [[None, None]]


def test_wrong_volume_in_the_result_is_refused(iso_conv, media, monkeypatch):
    monkeypatch.setattr(conversion, "add_normalization", lambda *a, **k: [-30.0])
    job = convert(iso_conv[1], media / "aula.mkv", "mp3", {"normalize": -5})
    assert job.status == "failed" and "o pedido foi -5" in job.error_message
    assert list((iso_conv[1] / "saida").iterdir()) == []


# Legendas


def test_subtitles_are_saved_apart_without_overwriting(iso_conv, media):
    folder = iso_conv[1] / "saida"
    folder.mkdir()
    (folder / "aula.por.srt").write_text("alheia", encoding="utf-8")
    probe, details = finished(iso_conv[1], media / "aula.mkv", "mp4", {"subtitles": "extract"})
    assert probe["subtitle_streams"] == [] and details["subtitle_files"] == [str(folder / "aula.por (1).srt")]
    text = (folder / "aula.por (1).srt").read_text(encoding="utf-8")
    assert "olá" in text and "mundo" in text and "\n00:00:01,0" in text
    assert (folder / "aula.por.srt").read_text(encoding="utf-8") == "alheia"
    assert sorted(p.name for p in folder.iterdir()) == ["aula.mp4", "aula.por (1).srt", "aula.por.srt"]
    job = convert(iso_conv[1], media / "aula.mkv", "mp3", {"subtitles": "extract"}, on_collision="fail")
    assert job.status == "failed" and "Já existe uma legenda" in job.error_message


def test_subtitles_can_be_left_out_and_picture_ones_are_explained(media):
    found = plan(media / "aula.mkv", "mkv", {"subtitles": "none", "tracks": "all"}, confirm_discard_streams=False)
    assert found["selected_subtitles"] == [] and not found["requires_discard_confirmation"]
    probe = mc.probe_media(media / "aula.mkv")
    text, = probe["subtitle_streams"]
    picture = {**text, "index": 9, "codec_name": "hdmv_pgs_subtitle"}
    options = {"profile": "mkv", "advanced": {"subtitles": "extract", "tracks": "all"}}
    with pytest.raises(mc.ConversionCompatibilityError, match="é imagem"):
        mc.plan_conversion({**probe, "subtitle_streams": [picture]}, options)
    with pytest.raises(mc.DiscardStreamsConfirmationError):  # a de texto sai; perder a outra pede confirmação
        mc.plan_conversion({**probe, "subtitle_streams": [text, picture]}, options)
    none = mc.plan_conversion({**probe, "subtitle_streams": []}, options)
    assert none["subtitle_files"] == [] and none["option_notes"] == ["não tem legenda para salvar"]


@pytest.mark.parametrize("text", ["", "1\n00:00:01,000 --> 00:00:02,000\n\n",
                                  "1\n00:00:05,000 --> 00:00:06,000\na\n\n2\n00:00:01,000 --> 00:00:02,000\nb\n"])
def test_empty_or_disordered_subtitle_is_refused(tmp_path, text):
    (tmp_path / "x.srt").write_text(text, encoding="utf-8")
    with pytest.raises(mc.MediaConversionError, match="legenda extraída"):
        mc.validate_subtitle_file(tmp_path / "x.srt")


def test_subtitle_is_not_lost_when_the_program_dies_right_after_publishing(tmp_path):
    temp, token = mc.create_exclusive_temp_dir(tmp_path, "j")
    (temp / "legenda_3.srt").write_text("texto", encoding="utf-8")
    final = tmp_path / "aula.mp4"
    final.write_bytes(b"pronto")
    result = mc.recover_conversion_artifacts({
        "temp_dir": str(temp), "temp_token": token, "intended_output_path": str(final),
        "artifact_identity": mc.get_file_identity(final),
        "subtitle_files": [{"name": "por", "temp_file": str(temp / "legenda_3.srt")}]})
    assert result["published_verified"] and result["temp_removed"] and not result["warnings"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["aula.mp4", "aula.por.srt"]


# Aceleração


@pytest.fixture
def card(monkeypatch):
    """Placa simulada: `card[encoder] = motivo` ("" funciona)."""
    found = {}
    monkeypatch.setattr(mc, "check_hardware_encoder", lambda name, **k: found.get(name, "não está nesta instalação"))
    return found


def test_a_listed_encoder_is_only_offered_after_a_real_conversion(monkeypatch):
    calls = []

    def fake(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0 if "h264_nvenc" in cmd else 1, b"video" if "h264_nvenc" in cmd else b"", b"")

    monkeypatch.setattr(mc, "_hardware_cache", {})
    monkeypatch.setattr(mc, "detect_encoders", lambda: {"h264_nvenc", "av1_nvenc"})
    monkeypatch.setattr(mc.subprocess, "run", fake)
    found = {item["encoder"]: item["problem"] for item in conversion.hardware_encoders()}
    assert found["h264_nvenc"] == "" and "teste falhou" in found["av1_nvenc"] and "instalação" in found["hevc_nvenc"]
    assert len(calls) == 2  # o que não está instalado nem é testado
    conversion.hardware_encoders()
    assert len(calls) == 2


def test_missing_encoders_are_explained_and_auto_uses_the_processor(media, card):
    source = media / "aula.mkv"
    card["hevc_nvenc"] = "a conversão de teste falhou neste computador"
    with pytest.raises(mc.ConversionCompatibilityError, match="hevc_nvenc não pode ser usada: a conversão de teste"):
        plan(source, "mp4", {"video_codec": "hevc", "hwaccel": "hevc_nvenc"})
    found = plan(source, "mp4", {"video_codec": "hevc", "hwaccel": "auto"})
    assert found["video_encoder"] == "libx265" and "usa o processador" in found["option_notes"][0]
    card["hevc_nvenc"] = ""
    assert plan(source, "mp4", {"video_codec": "hevc", "hwaccel": "auto"})["video_encoder"] == "hevc_nvenc"
    with pytest.raises(mc.ConversionCompatibilityError, match="'libx265' não está disponível"):
        plan(source, "mp4", {"video_codec": "hevc"}, encoders=ALL - {"libx265"})
    with pytest.raises(mc.ConversionCompatibilityError, match="'libopus' não está disponível"):
        plan(source, "mkv", {"audio_codec": "opus"}, encoders=ALL - {"libopus"})


def test_card_that_refuses_the_file(iso_conv, media, card, monkeypatch):
    """Automática refaz no processador e diz; escolhida pelo nome, falha sem trocar em silêncio."""
    card["h264_nvenc"] = ""
    real = conversion.run_ffmpeg_conversion

    def refuse(cmd, **kwargs):
        if "h264_nvenc" in cmd:
            Path(cmd[-1]).write_bytes(b"parcial")
            raise mc.MediaConversionError("sem sessões livres")
        return real(cmd, **kwargs)

    monkeypatch.setattr(conversion, "run_ffmpeg_conversion", refuse)
    source = media / "aula.mkv"
    probe, details = finished(iso_conv[1], source, "mp4", {"hwaccel": "auto", "max_height": 180})
    assert details["video_encoder"] == "libx264" and "sem sessões livres" in details["hardware_failure"]
    assert probe["video_streams"][0]["height"] == 180
    job = convert(iso_conv[1], source, "mp4", {"hwaccel": "h264_nvenc", "max_height": 180})
    assert job.status == "failed" and "sem sessões livres" in job.error_message
    assert [p.name for p in (iso_conv[1] / "saida").iterdir()] == ["aula.mp4"]


def test_result_of_another_encoder_is_refused(iso_conv, media, monkeypatch):
    real = conversion.run_ffmpeg_conversion
    monkeypatch.setattr(conversion, "run_ffmpeg_conversion",
                        lambda cmd, **k: {**real(cmd, **k), "encoders_used": {0: "outro"}})
    job = convert(iso_conv[1], media / "aula.mkv", "mp4", {"quality": "low"})
    assert job.status == "failed" and "usou outro" in job.error_message


@pytest.mark.parametrize("encoder, codec", [("h264_nvenc", "h264"), ("hevc_nvenc", "hevc")])
def test_real_card(iso_conv, media, encoder, codec):
    if mc.check_hardware_encoder(encoder):
        pytest.skip(f"sem {encoder} neste computador")
    job = convert(iso_conv[1], media / "aula.mkv", "mp4", {"video_codec": codec, "hwaccel": encoder, "quality": "high"})
    assert job.status == "done", job.error_message
    assert job.results[0]["details"]["video_encoder"] == encoder
    assert mc.probe_media(job.results[0]["output_file"])["video_streams"][0]["codec_name"] == codec


# Duração desconhecida


def test_unknown_duration_shows_activity_and_converts(iso_conv, media, monkeypatch):
    raw = iso_conv[1] / "bruto.h264"
    ff("-i", media / "aula.mkv", "-map", "0:v", "-c", "copy", raw)
    assert mc.probe_media(raw)["duration"] is None
    seen = []
    monkeypatch.setattr(jobs, "update_progress", lambda job_id, data: seen.append(data))
    probe, _ = finished(iso_conv[1], raw, "mkv", {"max_height": 180})
    assert probe["video_streams"][0]["height"] == 180 and abs(probe["duration"] - 2) < 0.3
    during = [data for data in seen if data.get("message") != "Conversão concluída"]
    assert during and all(data["percent"] is None and data["indeterminate"] for data in during)


# Tela

try:
    from test_qt_conversion import add, finish, output, page, settle, states  # noqa: F401
    from test_qt_new_transcription import until
    from test_qt_shell import qt_app, window_factory  # noqa: F401
except pytest.skip.Exception:
    page = None

qt = pytest.mark.skipif(page is None, reason="requer PySide6")
WORKING = [{"encoder": "h264_nvenc", "codec": "h264", "problem": ""},
           {"encoder": "hevc_nvenc", "codec": "hevc", "problem": "a conversão de teste falhou neste computador"}]


def pick(choice, value):
    index = choice.findData(value)
    assert index >= 0, [choice.itemText(n) for n in range(choice.count())]
    choice.setCurrentIndex(index)


def shown(page):
    return {choice.accessibleName() for _, choice in page.advanced.fields if not choice.isHidden()}


@pytest.fixture
def advanced_page(page, monkeypatch):
    monkeypatch.setattr(conversion, "hardware_encoders", lambda: WORKING)
    page.more.setChecked(True)
    until(lambda: page.advanced.hardware is not None)
    return page


@qt
def test_simple_screen_stays_simple(page, media):
    add(page, media / "aula.mkv", profile="mkv")
    assert page.advanced.isHidden() and "advanced" not in page.options()
    assert page.advanced.hardware is None  # a placa só é testada quando as opções abrem


@qt
def test_choices_follow_the_format(advanced_page, media):
    page, panel = advanced_page, advanced_page.advanced
    add(page, media / "aula.mkv", profile="mp4")
    assert {"Codec de vídeo", "Resolução", "Aceleração", "Volume", "Legendas"} <= shown(page)
    assert [panel.audio_track.itemText(n) for n in range(4)] == \
        ["A primeira", "Todas", "1ª · aac · estéreo", "2ª · eng · aac · mono"]
    assert "Faixa de vídeo" not in shown(page)
    assert panel.acceleration.findData("h264_nvenc") > 0
    pick(panel.video_codec, "hevc")
    assert not panel.acceleration.isEnabled() and "teste falhou" in panel.acceleration.toolTip()
    pick(page.format, "webm")
    assert panel.video_codec.findData("hevc") < 0 and panel.video_codec.currentData() is None
    pick(page.format, "flac")
    assert shown(page) == {"Faixa de áudio", "Canais", "Amostragem", "Volume", "Legendas"}
    pick(page.format, "remux")
    assert shown(page) == {"Faixa de áudio", "Legendas"} and panel.audio_track.itemText(0) == "Todas"


@qt
def test_chosen_options_are_converted_and_told(advanced_page, media):
    page, panel = advanced_page, advanced_page.advanced
    add(page, media / "aula.mkv", profile="mp4")
    pick(panel.height_, 360)
    pick(panel.audio_track, 1)
    pick(panel.channels, 1)
    pick(panel.subtitles, "extract")
    settle(page)
    detail = page.model.rows[0].detail
    assert "salva 1 legenda à parte" in detail and "já cabe em 360p" in detail and "sem recodificar" in detail
    pick(panel.quality, "low")
    settle(page)
    assert "recodifica" in page.model.rows[0].detail
    page.reencode.setChecked(False)
    settle(page)
    assert states(page) == ["Não converte"] and "opções escolhidas exigem recodificar" in page.about.text()
    page.reencode.setChecked(True)
    settle(page)
    page.items[0].plan.lost = ""  # a confirmação de faixas já é testada em test_qt_conversion
    options = page.options()
    assert options["audio_stream_index"] == 1
    assert options["advanced"] == {"max_height": 360, "quality": "low", "channels": 1, "subtitles": "extract"}
    page.more.setChecked(False)
    settle(page)
    assert "advanced" not in page.options()  # desmarcado, nada avançado vale


@qt
def test_variable_rate_of_the_source_is_told(advanced_page, media, tmp_path):
    page, source = advanced_page, tmp_path / "taxa.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=160x90:r=30:d=4", "-vf", "select='lt(t,2)+not(mod(n,3))'",
       "-fps_mode", "vfr", "-c:v", "libx264", source)
    told = "FPS variável na origem, média 21"
    add(page, source, media / "aula.mkv", profile="mp4")
    assert [told in row.detail for row in page.model.rows] == [True, False]
    assert states(page)[0] == "Pronto" and "sem recodificar" in page.model.rows[0].detail
    pick(page.advanced.fps, 24)
    settle(page)
    assert told in page.model.rows[0].detail and "recodifica, demora mais" in page.model.rows[0].detail
    page.more.setChecked(False)
    settle(page)
    assert told not in page.model.rows[0].detail  # a tela simples continua simples


@qt
def test_options_that_do_not_fit_say_why_and_the_result_names_the_subtitle(advanced_page, media):
    page, panel = advanced_page, advanced_page.advanced
    add(page, media / "aula.mkv", profile="mp3")
    pick(panel.hertz, 96000)
    settle(page)
    assert states(page) == ["Não converte"] and "MP3 não aceita 96000 Hz" in page.about.text()
    pick(panel.hertz, 44100)
    pick(panel.subtitles, "extract")
    settle(page)
    page.start.click()
    finish(page)
    assert "Criou aula.mp3 e 1 legenda" in page.model.rows[0].detail
    assert output(page) == ["aula.mp3", "aula.por.srt"]


@qt
def test_advanced_options_fit_at_the_smallest_size(advanced_page, media):
    page = advanced_page
    add(page, media / "aula.mkv", profile="mp4")
    page.window_.resize(page.window_.minimumSize())
    until(lambda: page.width() < 1000)
    right = page.scroll.viewport().width()
    for caption, choice in page.advanced.fields:
        if not choice.isHidden():
            assert choice.mapTo(page.scroll.widget(), choice.rect().topRight()).x() <= right
            assert caption.width() >= caption.sizeHint().width()
