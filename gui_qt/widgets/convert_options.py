"""Opções avançadas do conversor. Mostra só o que vale para o formato; quem decide o resto é o serviço."""

from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtWidgets import QGridLayout, QWidget

from app.conversion import advanced_choices

COLUMNS = 4
AUDIO = ("mp3", "m4a", "wav", "flac")
KEEP = (None, "Original")
HEIGHTS = (KEEP, (2160, "2160p (4K)"), (1440, "1440p"), (1080, "1080p"), (720, "720p"), (480, "480p"), (360, "360p"))
RATES = (KEEP, *((fps, str(fps)) for fps in (24, 25, 30, 50, 60)))
QUALITY = ((None, "Automática"), ("high", "Alta"), ("medium", "Média"), ("low", "Baixa"),
           *((kbps, f"{kbps / 1000:g} Mbps fixos".replace(".", ","))
             for kbps in (1000, 2500, 5000, 10000, 20000)))
KBPS = ((None, "Automática"), *((n, f"{n} kbps") for n in (64, 96, 128, 192, 256, 320)))
CHANNELS = (KEEP, (1, "Mono"), (2, "Estéreo"))
HERTZ = (KEEP, *((n, f"{n} Hz") for n in (16000, 22050, 32000, 44100, 48000, 96000)))
VOLUME = (KEEP, (-14, "-14 (internet)"), (-16, "-16 (podcast)"), (-23, "-23 (TV)"))  # LUFS
SUBTITLES = (("copy", "Manter"), ("extract", "Salvar em .srt"), ("none", "Tirar"))
CARDS = {"nvenc": "Placa NVIDIA"}


def ordinal(track, number):
    """Nome de uma faixa: a posição e o que se sabe dela."""
    known = [track.get("language") if track.get("language") != "und" else "", track.get("codec"),
             {1: "mono", 2: "estéreo"}.get(track.get("channels"), "")]
    return " · ".join([f"{number + 1}ª", *(part for part in known if part)])


class AdvancedOptions(QWidget):
    changed = Signal()

    def __init__(self, page):
        super().__init__()
        self.setObjectName("pageBody")  # fundo transparente
        self.page = page
        self.hardware = None  # None: ainda não testada
        self.tracks = {}
        self.profile = "mp4"
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(12)
        self.grid.setVerticalSpacing(6)
        for column in range(COLUMNS):
            self.grid.setColumnStretch(column, 1)
        self.fields = []
        self.video_codec = self._field("Codec de vídeo")
        self.height_ = self._field("Resolução", HEIGHTS, "Diminui o vídeo até caber. Nunca aumenta")
        self.fps = self._field("Quadros por segundo", RATES)
        self.quality = self._field("Qualidade do vídeo", QUALITY, "Mais qualidade dá um arquivo maior")
        self.acceleration = self._field("Aceleração")
        self.video_track = self._field("Faixa de vídeo")
        self.audio_track = self._field("Faixa de áudio")
        self.audio_codec = self._field("Codec de áudio")
        self.kbps = self._field("Taxa do áudio", KBPS)
        self.channels = self._field("Canais", CHANNELS)
        self.hertz = self._field("Amostragem", HERTZ)
        self.volume = self._field("Volume", VOLUME, "Volume médio em LUFS. Mede o áudio e ajusta até o escolhido, sem distorcer")
        self.subtitles = self._field("Legendas", SUBTITLES, "Salvar em .srt cria um arquivo de legenda ao lado do convertido")
        self.set_format("mp4")

    def _field(self, name, items=(), tip=None):
        choice = self.page.choice(name, items, tip)
        choice.setMinimumWidth(0)
        choice.setSizeAdjustPolicy(choice.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        choice.setMinimumContentsLength(8)
        choice.currentIndexChanged.connect(self._picked)
        self.fields.append((self.page.caption(name, choice), choice))
        return choice

    @staticmethod
    def _fill(choice, items):
        """Troca as opções e mantém a escolhida, se ainda existir."""
        chosen = choice.currentData()
        with QSignalBlocker(choice):
            choice.clear()
            for code, text in items:
                choice.addItem(text, code)
            choice.setCurrentIndex(max(0, choice.findData(chosen)))
        choice.view().setMinimumWidth(choice.view().sizeHintForColumn(0) + 24)  # a lista mostra o nome inteiro

    def _picked(self):
        if self.sender() is self.video_codec:
            self._fill_acceleration()
        self.changed.emit()

    # O que aparece

    def set_format(self, profile):
        self.profile = profile
        sound_only, remux = profile in AUDIO, profile == "remux"
        codecs = advanced_choices(profile)
        self._fill(self.video_codec, [(None, "Do formato"), *codecs["video_codecs"]])
        self._fill(self.audio_codec, [(None, "Do formato"), *codecs["audio_codecs"]])
        self._fill(self.subtitles, [("copy", "Não salvar"), SUBTITLES[1]] if sound_only else SUBTITLES)
        self._fill_tracks()
        self._fill_acceleration()
        picture = {self.video_codec, self.height_, self.fps, self.quality, self.acceleration}
        hidden = set()
        if sound_only or remux:
            hidden |= picture | {self.audio_codec}
        if remux:
            hidden |= {self.kbps, self.channels, self.hertz, self.volume}
        if profile in ("wav", "flac"):
            hidden.add(self.kbps)  # sem perda: não há taxa a escolher
        if sound_only or len(self.tracks.get("video", ())) < 2:
            hidden.add(self.video_track)
        shown = 0
        for caption, choice in self.fields:
            self.grid.removeWidget(caption)
            self.grid.removeWidget(choice)
            for widget in (caption, choice):
                widget.setVisible(choice not in hidden)
            if choice not in hidden:
                row, column = divmod(shown, COLUMNS)
                self.grid.addWidget(caption, 2 * row, column)
                self.grid.addWidget(choice, 2 * row + 1, column)
                shown += 1

    def set_tracks(self, tracks):
        """tracks: {"video": [faixa], "audio": [faixa]} do arquivo com mais faixas."""
        if tracks != self.tracks:
            self.tracks = tracks
            self.set_format(self.profile)

    def _fill_tracks(self):
        for choice, kind in ((self.video_track, "video"), (self.audio_track, "audio")):
            first = [(None, "Todas")] if self.profile == "remux" else [(None, "A primeira")]
            if self.profile not in AUDIO and self.profile != "remux" and kind == "audio":
                first.append(("all", "Todas"))
            found = list(self.tracks.get(kind, ()))
            chosen = choice.currentData()
            if isinstance(chosen, int):  # a escolhida continua na lista mesmo sem os arquivos
                found += [{}] * (chosen + 1 - len(found))
            self._fill(choice, first + [(n, ordinal(track, n)) for n, track in enumerate(found)])

    def set_hardware(self, found):
        self.hardware = found
        self._fill_acceleration()

    def _fill_acceleration(self):
        codecs = advanced_choices(self.profile)["video_codecs"]
        code = self.video_codec.currentData() or (codecs[0][0] if codecs else None)
        cards = [item for item in self.hardware or () if item["codec"] == code]
        working = [item["encoder"] for item in cards if not item["problem"]]
        if self.hardware is None:
            items, tip = [(None, "Testando…")], "Testando a placa de vídeo com uma conversão curta"
        elif working:
            items = [(None, "Desligada"), ("auto", "Automática"),
                     *((name, CARDS.get(name.rsplit("_", 1)[-1], name)) for name in working)]
            tip = "Usa a placa de vídeo, mais rápida. A mesma qualidade pode dar um arquivo maior"
        else:
            name = dict(codecs).get(code, "")
            items = [(None, "Indisponível")]
            tip = "; ".join(f"{item['encoder']}: {item['problem']}" for item in cards) or \
                f"Nenhuma placa de vídeo converte {name}"
        self._fill(self.acceleration, items)
        self.acceleration.setEnabled(bool(working))
        self.acceleration.setToolTip(tip)

    # O que foi escolhido

    def value(self):
        """Opções para o serviço, só com o que aparece na tela."""
        def pick(choice):
            return None if choice.isHidden() else choice.currentData()

        quality, track = pick(self.quality), pick(self.audio_track)
        chosen = {
            "video_codec": pick(self.video_codec), "max_height": pick(self.height_), "fps": pick(self.fps),
            "quality": quality if isinstance(quality, str) else None,
            "video_bitrate": quality if isinstance(quality, int) else None,
            "hwaccel": pick(self.acceleration), "audio_codec": pick(self.audio_codec),
            "audio_bitrate": pick(self.kbps), "channels": pick(self.channels), "sample_rate": pick(self.hertz),
            "normalize": pick(self.volume), "subtitles": pick(self.subtitles),
            "tracks": "all" if track == "all" else None,
        }
        out = {"advanced": {key: value for key, value in chosen.items() if value not in (None, "copy")}}
        for key, number in (("audio_stream_index", track), ("video_stream_index", pick(self.video_track))):
            if isinstance(number, int):
                out[key] = number
        return out
