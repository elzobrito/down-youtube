import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from core.audio import AudioProcessor
from utils.runtime_stats import (
    GpuMonitor,
    WhisperSampler,
    new_process_group_kwargs,
    register_child,
    stop_child,
    unregister_child,
)


# Defaults aligned with config.DEFAULT_SETTINGS
DEFAULT_LONG_AUDIO_THRESHOLD_SECONDS = 600.0  # > 10 minutes
DEFAULT_CHUNK_SECONDS = 300.0  # 5-minute owned intervals
DEFAULT_CHUNK_OVERLAP_SECONDS = 5.0


class WhisperDiagnostics:
    """Read startup lines (before VAD) and observed progress lines from stderr."""

    _PROGRESS_RE = re.compile(r"whisper_print_progress_callback:\s*progress\s*=\s*(\d+)\s*%")

    def __init__(self):
        self.capable = None
        self.progress_percent = None
        self._model = self._selected = None
        self._failed = self._no_gpu = self._vad = False
        self._buffers = set()
        self._pending = b""
        self._gpus = self._asked = self._cuda_error = None

    def read(self, stream, *, final=False):
        while True:
            data = stream.read(65536)
            if not data and not final:
                return
            lines = re.split(rb"[\r\n]+", self._pending + data)
            self._pending = lines.pop()
            if not data:
                lines.append(self._pending)
                self._pending = b""
            for raw in lines:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                prog = self._PROGRESS_RE.search(line)
                if prog:
                    val = max(0, min(100, int(prog.group(1))))
                    if self.progress_percent is None or val > self.progress_percent:
                        self.progress_percent = val
                    continue
                if not self._vad:
                    if line.startswith("whisper_vad") or "VAD is enabled" in line:
                        self._vad = True
                        continue
                    self._parse(line)
            # Ignore oversized non-diagnostic lines without retaining the log.
            if len(self._pending) > 4096:
                self._pending = b""
            if not data or not final:
                return

    def _parse(self, line):
        if line.startswith("ggml_cuda_init:"):
            self.capable = True
            count = re.search(r"found (\d+) CUDA devices", line)
            if count:
                self._gpus = int(count[1])
            elif "failed to initialize CUDA:" in line:
                self._cuda_error = line.split("failed to initialize CUDA:", 1)[1].strip()
        asked = re.search(r"gpu_device\s*=\s*(\d+)", line)
        if asked:
            self._asked = int(asked[1])
        if "failed to initialize" in line:
            self._failed = True
        model = re.match(r"whisper_model_load:\s+(CUDA\d+|CPU)\s+total size\s*=", line)
        if model:
            device = model[1]
            if device.startswith("CUDA"):
                self.capable = True
                self._model = device
            elif not self._model:
                self._model = device
        if line == "whisper_backend_init_gpu: no GPU found":
            self._no_gpu = True
        if self._model and line == f"whisper_backend_init_gpu: using {self._model} backend":
            self._selected = self._model
        if self._selected or self._no_gpu:
            buffer = re.match(r"whisper_init_state:\s+compute buffer \((\w+)\)", line)
            if buffer:
                self._buffers.add(buffer[1])

    @property
    def backend(self):
        if not {"conv", "encode", "cross", "decode"} <= self._buffers:
            return None
        if self._model == "CPU" and self._no_gpu:
            return "CPU"
        if self._selected and not self._failed and not self._no_gpu:
            return self._selected
        return None

    @property
    def problem(self):
        """Por que a placa pedida não foi usada."""
        if self._cuda_error:
            return f"o CUDA não iniciou ({self._cuda_error})"
        if not self.capable:
            return "este whisper-cli não tem suporte a CUDA"
        if self._gpus is not None and self._asked is not None and self._asked >= self._gpus:
            return f"a placa {self._asked} não existe neste computador"
        return "o whisper-cli não encontrou placa compatível"


class Transcriber:
    _cli_help_cache = {}
    _cli_help_timeout = 5.0

    def __init__(
        self,
        cli_path="whisper-cli",
        model_path="ggml-small.bin",
        language="portuguese",
        threads=0,
        beam_size=1,
        best_of=1,
        use_gpu=False,
        logger=None,
        progress_callback=None,
        cancel_check_callback=None,
        long_audio_threshold_seconds=DEFAULT_LONG_AUDIO_THRESHOLD_SECONDS,
        chunk_seconds=DEFAULT_CHUNK_SECONDS,
        chunk_overlap_seconds=DEFAULT_CHUNK_OVERLAP_SECONDS,
        prefer_silence_chunks=True,
        silence_search_seconds=15,
        vad_enabled=False,
        vad_model_path="",
        max_context=0,
        suppress_nst=True,
        ffmpeg_path="ffmpeg",
        gpu_index=None,
        require_gpu=False,
    ):
        self.cli_path = cli_path
        self.model_path = model_path
        self.language = language
        self.threads = threads
        self.beam_size = beam_size
        self.best_of = best_of
        self.use_gpu = use_gpu
        self.gpu_index = gpu_index  # None: a primeira que o whisper-cli achar
        self.require_gpu = bool(require_gpu)  # sem a placa, para em vez de seguir na CPU
        self.gpu_problem = None  # por que a placa não foi usada, na execução observada
        self.logger = logger
        self.progress_callback = progress_callback
        self.cancel_check = cancel_check_callback or (lambda: False)
        self.long_audio_threshold_seconds = float(long_audio_threshold_seconds)
        self.chunk_seconds = float(chunk_seconds)
        self.chunk_overlap_seconds = float(chunk_overlap_seconds)
        self.prefer_silence_chunks = bool(prefer_silence_chunks)
        self.silence_search_seconds = float(silence_search_seconds)
        self.vad_enabled = bool(vad_enabled)
        self.vad_model_path = str(vad_model_path or "").strip()
        self.max_context = int(max_context)
        self.suppress_nst = bool(suppress_nst)
        self.ffmpeg_path = ffmpeg_path
        self.last_error = None
        self.last_segments = None
        self.last_suppressed_repeat_segments = 0
        self._gpu_notice_logged = False
        self._no_gpu_notice_logged = False
        self._monitor = None
        self._backends = set()
        self.gpu_capable = None
        self._last_cli_help_error = None
        self._in_chunked_mode = False
        self._in_transcribe_run = False
        self._run_cli_help_checked = False
        self._run_cli_help = ""

    @property
    def backend(self):
        if not self._backends or None in self._backends:
            return "Indeterminado"
        if len(self._backends) > 1:
            return "Misto"
        return next(iter(self._backends))

    def _record_backend(self, diagnostics):
        device = diagnostics.backend
        self.gpu_capable = diagnostics.capable
        if device not in self._backends:
            self._backends.add(device)
            self._log(f"Whisper · backend observado: {device or 'indeterminado'}")
            # Sem placa, o whisper-cli segue na CPU e termina com sucesso, sem avisar.
            if self.use_gpu and not self.require_gpu and device == "CPU":
                self.gpu_problem = getattr(diagnostics, "problem", None) or "não informado"
                self._log(f"⚠️ A GPU não foi usada; a transcrição seguiu na CPU. Motivo: {self.gpu_problem}.")

    def _missing_gpu(self, diagnostics):
        """Motivo para parar quando a placa é exigida e o whisper-cli usou outro dispositivo."""
        seen = diagnostics.backend
        if not (self.use_gpu and self.require_gpu) or seen is None:
            return None
        if seen == "CPU":
            return f"GPU indisponível: {diagnostics.problem}"
        if self.gpu_index is not None and seen != f"CUDA{self.gpu_index}":
            return f"GPU indisponível: o whisper-cli usou {seen} em vez da placa {self.gpu_index}"
        return None

    def _log(self, message):
        if self.logger:
            self.logger(message)

    def _effective_threads(self):
        return self.threads if self.threads and self.threads > 0 else os.cpu_count() or 1

    def _progress(self, data):
        if isinstance(data, dict) and data.get("stage") == "transcription":
            data.setdefault("gpu_requested", bool(self.use_gpu))
            data.setdefault("gpu_capable", self.gpu_capable)
            data.setdefault("backend", self.backend if self._backends else "Verificando")
            data.setdefault("threads", self.threads or 0)
            if "effective_threads" not in data:
                data["effective_threads"] = self._effective_threads()
            data.setdefault("observed_threads", None)
            data.setdefault("whisper_cpu_percent", None)
        if self.progress_callback:
            self.progress_callback(data)

    def transcribe(self, audio_path, output_dir=None, duration=None):
        self._backends.clear()
        self.gpu_capable = self.gpu_problem = None
        self._gpu_notice_logged = self._no_gpu_notice_logged = False
        self._last_cli_help_error = None
        self._in_transcribe_run = True
        self._run_cli_help_checked = False
        self._run_cli_help = ""
        self._monitor = GpuMonitor()
        try:
            return self._transcribe(audio_path, output_dir, duration)
        finally:
            self._in_transcribe_run = False
            self._run_cli_help_checked = False
            self._run_cli_help = ""
            self._monitor.close()
            self._monitor = None

    def _transcribe(self, audio_path, output_dir, duration):
        if not audio_path or not os.path.exists(audio_path):
            raise FileNotFoundError(f"Audio not found: {audio_path}")

        output_dir = output_dir or str(Path(audio_path).parent)
        os.makedirs(output_dir, exist_ok=True)

        if duration is None:
            duration = AudioProcessor(ffmpeg_path=self.ffmpeg_path).get_wav_duration(audio_path)

        if AudioProcessor.should_chunk_duration(duration, self.long_audio_threshold_seconds):
            self._log(
                f"ℹ️ Áudio longo ({duration:.0f}s > {self.long_audio_threshold_seconds:.0f}s): "
                f"transcrição em pedaços de {self.chunk_seconds:.0f}s "
                f"com {self.chunk_overlap_seconds:.0f}s de sobreposição."
            )
            return self._transcribe_chunked(audio_path, output_dir, duration)

        return self._transcribe_single(audio_path, output_dir, duration=duration)

    def _transcribe_chunked(self, audio_path, output_dir, duration):
        """Split long audio, transcribe each piece, merge TXT/SRT with time offsets."""
        self.last_error = None
        self.last_segments = None
        self.last_suppressed_repeat_segments = 0
        audio_processor = AudioProcessor(
            ffmpeg_path=self.ffmpeg_path,
            logger=self.logger,
            progress_callback=self.progress_callback,
        )
        temp_dir = tempfile.mkdtemp(prefix="yt_whisper_chunks_")
        chunk_paths = []
        try:
            if self.cancel_check():
                self.last_error = "Processamento cancelado"
                return None

            chunks = audio_processor.split_wav_into_chunks(
                audio_path,
                chunk_seconds=self.chunk_seconds,
                output_dir=temp_dir,
                prefix=Path(audio_path).stem + "_part",
                overlap_seconds=self.chunk_overlap_seconds,
                prefer_silence=self.prefer_silence_chunks,
                silence_search_seconds=self.silence_search_seconds,
            )
            if not chunks:
                self.last_error = "Falha ao fatiar audio longo"
                self._log(f"❌ {self.last_error}")
                return None

            chunk_paths = [c["path"] for c in chunks]
            n = len(chunks)
            self._log(
                f"ℹ️ {n} pedaço(s) de ~{self.chunk_seconds:.0f}s para Whisper; "
                f"overlap={self.chunk_overlap_seconds:.0f}s, "
                f"corte_em_silencio={'sim' if self.prefer_silence_chunks else 'não'}."
            )

            merged_segments = []
            fallback_text = ""
            wall_start = time.perf_counter()

            # Compute non-overlapping owned duration weights per chunk
            weights = []
            for i, c in enumerate(chunks):
                o_start = float(c.get("owned_start", c.get("start", 0.0)))
                if "owned_end" in c and c["owned_end"] is not None:
                    o_end = float(c["owned_end"])
                elif i + 1 < len(chunks) and "owned_start" in chunks[i + 1]:
                    o_end = float(chunks[i + 1]["owned_start"])
                else:
                    o_end = float(c.get("start", 0.0)) + float(c.get("length", 0.0))
                w = max(0.0, o_end - o_start)
                if w <= 0.0:
                    w = max(0.001, float(c.get("length", 1.0)))
                weights.append(w)
            total_weight = sum(weights) or 1.0

            completed_weight = 0.0
            progress_state = {"max_percent": 0, "confirmed": False}

            for chunk in chunks:
                if self.cancel_check():
                    self.last_error = "Processamento cancelado"
                    return None

                idx = chunk["index"]
                offset = float(chunk["start"])
                chunk_duration = float(chunk["length"])
                owned_start = float(chunk.get("owned_start", offset))
                chunk_weight = weights[idx]

                if idx >= 1:
                    progress_state["confirmed"] = True

                if progress_state["confirmed"]:
                    base_pct = min(
                        99,
                        max(progress_state["max_percent"], int((completed_weight / total_weight) * 100)),
                    )
                    progress_state["max_percent"] = base_pct
                    self._progress(
                        {
                            "stage": "transcription",
                            "percent": base_pct,
                            "indeterminate": False,
                            "progress_observed": True,
                            "elapsed": self._format_elapsed(time.perf_counter() - wall_start),
                            "message": f"Pedaço {idx + 1}/{n}",
                            "backend": self.backend if self._backends else "Verificando",
                        }
                    )
                else:
                    self._progress(
                        {
                            "stage": "transcription",
                            "percent": 0,
                            "indeterminate": True,
                            "progress_observed": False,
                            "elapsed": self._format_elapsed(time.perf_counter() - wall_start),
                            "message": f"Pedaço {idx + 1}/{n}",
                            "backend": "Verificando",
                        }
                    )

                # Capture outer callback BEFORE wrapping. Calling self._progress from
                # the wrapper would re-enter the wrapper (infinite recursion).
                original_cb = self.progress_callback

                def _chunk_progress(
                    data,
                    _idx=idx,
                    _n=n,
                    _start=wall_start,
                    _orig=original_cb,
                    _done_w=completed_weight,
                    _w=chunk_weight,
                    _total_w=total_weight,
                    _state=progress_state,
                ):
                    if not isinstance(data, dict):
                        if _orig:
                            _orig(data)
                        return
                    if data.get("stage") != "transcription":
                        if _orig:
                            _orig(data)
                        return

                    payload = dict(data)
                    observed = bool(data.get("progress_observed"))
                    if observed:
                        _state["confirmed"] = True
                        try:
                            local = min(100.0, max(0.0, float(data.get("percent") or 0.0)))
                        except (TypeError, ValueError):
                            local = 0.0
                        overall = int(((_done_w + _w * (local / 100.0)) / _total_w) * 100)
                        overall = min(99, max(_state["max_percent"], overall))
                        _state["max_percent"] = overall
                        payload["percent"] = overall
                        payload["indeterminate"] = False
                    elif _state["confirmed"] or _idx >= 1:
                        _state["confirmed"] = True
                        payload["percent"] = _state["max_percent"]
                        payload["indeterminate"] = False
                    else:
                        payload["percent"] = 0
                        payload["indeterminate"] = True

                    payload["elapsed"] = self._format_elapsed(time.perf_counter() - _start)
                    payload["message"] = f"Pedaço {_idx + 1}/{_n}"
                    if _orig:
                        _orig(payload)

                self.progress_callback = _chunk_progress
                self._in_chunked_mode = True
                try:
                    txt_path = self._transcribe_single(
                        chunk["path"],
                        output_dir=temp_dir,
                        duration=chunk_duration,
                        set_segments=False,
                    )
                finally:
                    self._in_chunked_mode = False
                    self.progress_callback = original_cb

                if not txt_path or self.cancel_check():
                    if not self.last_error:
                        self.last_error = f"Falha na transcricao do pedaco {idx + 1}/{n}"
                    return None

                completed_weight += chunk_weight
                progress_state["confirmed"] = True
                done_pct = min(
                    99,
                    max(progress_state["max_percent"], int((completed_weight / total_weight) * 100)),
                )
                progress_state["max_percent"] = done_pct
                self._progress(
                    {
                        "stage": "transcription",
                        "percent": done_pct,
                        "indeterminate": False,
                        "progress_observed": True,
                        "elapsed": self._format_elapsed(time.perf_counter() - wall_start),
                        "message": f"Pedaço {idx + 1}/{n}",
                    }
                )

                text = self._read_text(txt_path)

                srt_path = self._srt_path_for_txt(txt_path)
                if srt_path and srt_path.exists():
                    shifted = self._shift_srt_content(self._read_text(srt_path), offset)
                    merged_segments = self._merge_timestamped_segments(
                        merged_segments,
                        self._parse_srt(shifted) or [],
                        owned_start=owned_start,
                    )
                elif text:
                    # Fallback segment without fine timing
                    merged_segments = self._merge_timestamped_segments(
                        merged_segments,
                        [
                        {
                            "start": offset,
                            "end": offset + chunk_duration,
                            "text": text.strip(),
                        }
                        ],
                        owned_start=owned_start,
                    )
                if text:
                    fallback_text = self._merge_text_overlap(fallback_text, text.strip())

            if self.cancel_check():
                self.last_error = "Processamento cancelado"
                return None

            final_txt = self._final_txt_path(audio_path)
            final_srt = self._final_srt_path(audio_path)
            # Prefer writing beside the source audio (same as single-pass whisper layout)
            final_txt.parent.mkdir(parents=True, exist_ok=True)

            segment_text = "\n".join(
                str(segment.get("text") or "").strip()
                for segment in merged_segments
                if str(segment.get("text") or "").strip()
            )
            full_text = (segment_text or fallback_text).strip()
            if full_text:
                full_text += "\n"
            final_txt.write_text(full_text, encoding="utf-8")

            srt_body = self._segments_to_srt(merged_segments)
            final_srt.write_text(srt_body, encoding="utf-8")

            # Also place copies in output_dir when it differs from the audio folder
            out_dir = Path(output_dir)
            if out_dir.resolve() != final_txt.parent.resolve():
                out_txt = out_dir / final_txt.name
                out_srt = out_dir / final_srt.name
                out_txt.write_text(full_text, encoding="utf-8")
                out_srt.write_text(srt_body, encoding="utf-8")
                final_txt = out_txt

            self.last_segments = merged_segments or None
            if self.last_suppressed_repeat_segments:
                self._log(
                    "ℹ️ Proteção anti-loop removeu "
                    f"{self.last_suppressed_repeat_segments} segmento(s) repetido(s)."
                )
            self._progress(
                {
                    "stage": "transcription",
                    "percent": 100,
                    "indeterminate": False,
                    "progress_observed": True,
                    "elapsed": self._format_elapsed(time.perf_counter() - wall_start),
                    "message": f"{n} pedaços mesclados",
                }
            )
            self._log(f"✅ Transcrição longa mesclada: {final_txt}")
            return str(final_txt)
        except Exception as exc:
            self.last_error = str(exc)
            self._log(f"❌ Erro na transcricao chunked: {exc}")
            return None
        finally:
            AudioProcessor.cleanup_chunk_artifacts(chunk_paths)
            try:
                # remove any leftover files in temp_dir then the dir
                for leftover in Path(temp_dir).glob("*"):
                    try:
                        leftover.unlink()
                    except Exception:
                        pass
                os.rmdir(temp_dir)
            except Exception:
                pass

    def _transcribe_single(self, audio_path, output_dir=None, duration=None, set_segments=True):
        """Run whisper-cli once on a single audio file. Returns path to .txt or None."""
        output_dir = output_dir or str(Path(audio_path).parent)
        os.makedirs(output_dir, exist_ok=True)

        comando = [
            self.cli_path,
            "-f",
            audio_path,
            "-l",
            self.language,
            "-m",
            self.model_path,
            "--output-txt",
            "--output-srt",
        ]

        effective_threads = self._effective_threads()
        comando.extend(["-t", str(effective_threads)])

        if self._cli_supports_option("--print-progress"):
            comando.append("--print-progress")
        elif self._cli_supports_option("-pp"):
            comando.append("-pp")

        if self.beam_size and self.beam_size > 0:
            if self._cli_supports_option("--beam-size"):
                comando.extend(["--beam-size", str(self.beam_size)])
            elif self._cli_supports_option("-bs"):
                comando.extend(["-bs", str(self.beam_size)])

        if self.best_of and self.best_of > 0:
            if self._cli_supports_option("--best-of"):
                comando.extend(["--best-of", str(self.best_of)])
            elif self._cli_supports_option("-bo"):
                comando.extend(["-bo", str(self.best_of)])

        if self.max_context >= 0 and self._cli_supports_option("--max-context"):
            comando.extend(["--max-context", str(self.max_context)])

        if self.suppress_nst and self._cli_supports_option("--suppress-nst"):
            comando.append("--suppress-nst")

        if self.vad_enabled:
            if not self.vad_model_path or not Path(self.vad_model_path).is_file():
                self._log(
                    "⚠️ VAD solicitado, mas o modelo VAD não existe; "
                    "transcrição seguirá sem VAD."
                )
            elif self._cli_supports_option("--vad") and self._cli_supports_option(
                "--vad-model"
            ):
                comando.extend(["--vad", "--vad-model", self.vad_model_path])
                if self._cli_supports_option("--vad-max-speech-duration-s"):
                    comando.extend(["--vad-max-speech-duration-s", "30"])
                if self._cli_supports_option("--vad-samples-overlap"):
                    comando.extend(["--vad-samples-overlap", "0.20"])
            elif self._last_cli_help_error:
                self._log(
                    f"⚠️ Não foi possível verificar suporte a VAD ({self._last_cli_help_error}); "
                    "opção ignorada."
                )
            else:
                self._log("⚠️ whisper-cli atual não oferece VAD; opção ignorada.")

        if self.use_gpu:
            if not self._gpu_notice_logged:
                self._log("ℹ️ GPU solicitada. Verificando o backend do Whisper.")
                self._gpu_notice_logged = True
            if self.gpu_index is not None:
                option = next((o for o in ("--device", "-dev") if self._cli_supports_option(o)), None)
                if option:
                    comando.extend([option, str(self.gpu_index)])
                elif self.gpu_index:
                    self.last_error = "GPU indisponível: este whisper-cli não permite escolher a placa"
                    self._log(f"❌ {self.last_error}")
                    return None
        else:
            if self._cli_supports_option("--no-gpu"):
                comando.append("--no-gpu")
            elif self._cli_supports_option("-ng"):
                comando.append("-ng")
            elif not self._no_gpu_notice_logged:
                if self._last_cli_help_error:
                    self._log(
                        f"⚠️ GPU desmarcada, mas não foi possível verificar suporte a --no-gpu "
                        f"({self._last_cli_help_error}); não foi possível impor CPU."
                    )
                else:
                    self._log(
                        "⚠️ GPU desmarcada, mas o whisper-cli atual não oferece --no-gpu; "
                        "não foi possível impor CPU."
                    )
                self._no_gpu_notice_logged = True

        process = error_path = None
        try:
            self.last_error = None
            if set_segments:
                self.last_segments = None
            self._progress("Transcrevendo...")

            env = self._build_subprocess_env()

            error_path = self._create_temp_error_file()
            with open(error_path, "wb") as err_file:
                process = subprocess.Popen(
                    comando,
                    stdout=subprocess.DEVNULL,
                    stderr=err_file,
                    cwd=output_dir,
                    env=env,
                    **new_process_group_kwargs(),
                )
            if not register_child(process):
                self.last_error = "Processamento cancelado"
                return None

            start_time = time.perf_counter()
            sampler = WhisperSampler(process)
            diagnostics = WhisperDiagnostics()
            next_progress = start_time
            last_reported_progress = None
            if self._monitor:
                self._monitor.attach(process)
            with open(error_path, "rb") as diagnostic_stream:
                while process.poll() is None:
                    if self.cancel_check():
                        self.last_error = "Processamento cancelado"
                        stop_child(process)
                        return None

                    diagnostics.read(diagnostic_stream)
                    if self._missing_gpu(diagnostics):
                        break
                    now = time.perf_counter()
                    observed_pct = diagnostics.progress_percent
                    progress_changed = (
                        observed_pct is not None and observed_pct != last_reported_progress
                    )
                    if now >= next_progress or progress_changed:
                        next_progress = now + 0.5
                        elapsed = now - start_time
                        cpu, observed = sampler.sample()
                        gpu = self._monitor.sample(process) if self._monitor else {}
                        if observed_pct is not None:
                            last_reported_progress = observed_pct
                            reported_pct = min(99, max(0, int(observed_pct)))
                            is_indeterminate = False
                            is_observed = True
                        else:
                            reported_pct = 0
                            is_indeterminate = True
                            is_observed = False
                        self._progress({
                            "stage": "transcription",
                            "percent": reported_pct,
                            "indeterminate": is_indeterminate,
                            "progress_observed": is_observed,
                            "elapsed": self._format_elapsed(elapsed),
                            "model": self.model_path or "",
                            "effective_threads": effective_threads,
                            "observed_threads": observed,
                            "whisper_cpu_percent": cpu,
                            "sample_at": time.monotonic(),
                            "backend": diagnostics.backend or "Verificando",
                            "gpu_capable": diagnostics.capable,
                            **gpu,
                        })
                    try:
                        process.wait(timeout=0.1)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if self._missing_gpu(diagnostics):
                    stop_child(process)
                returncode = process.wait()
                diagnostics.read(diagnostic_stream, final=True)

            self._record_backend(diagnostics)
            missing = self._missing_gpu(diagnostics)
            if missing and not self.cancel_check():
                self.last_error = missing
                self._log(f"❌ {missing}")
                return None

            if returncode == 0 and not self.cancel_check():
                arquivo_txt = self._find_output_txt(audio_path, output_dir)
                if arquivo_txt:
                    if not self._in_chunked_mode:
                        self._progress(
                            {
                                "stage": "transcription",
                                "percent": 100,
                                "indeterminate": False,
                                "progress_observed": True,
                                "elapsed": self._format_elapsed(
                                    time.perf_counter() - start_time
                                ),
                                "model": self.model_path or "",
                                "effective_threads": effective_threads,
                            }
                        )
                    if set_segments:
                        self.last_segments = self._load_segments_for(arquivo_txt)
                    return str(arquivo_txt)

                self._log_transcription_error(
                    "Arquivo de saida nao encontrado",
                    comando,
                    audio_path,
                    output_dir,
                    self._read_error_file(error_path),
                )
                return None

            if not self.cancel_check():
                self._log_transcription_error(
                    "Erro na transcricao",
                    comando,
                    audio_path,
                    output_dir,
                    self._read_error_file(error_path),
                )
            return None

        except Exception as exc:
            self.last_error = str(exc)
            self._log(f"❌ Erro na transcricao: {exc}")
            return None

        finally:
            try:
                if process is not None:
                    try:
                        stop_child(process)
                    finally:
                        unregister_child(process)
            finally:
                if error_path:
                    Path(error_path).unlink(missing_ok=True)

    def _find_output_txt(self, audio_path, output_dir):
        candidates = [
            Path(audio_path).with_suffix(".wav.txt") if Path(audio_path).suffix == ".wav" else None,
            Path(str(audio_path) + ".txt"),
            Path(audio_path).with_suffix(".txt"),
            Path(output_dir) / (Path(audio_path).name + ".txt"),
            Path(output_dir) / Path(audio_path).with_suffix(".wav.txt").name,
            Path(output_dir) / Path(audio_path).with_suffix(".txt").name,
        ]
        for candidate in candidates:
            if candidate is not None and candidate.exists():
                return candidate
        return None

    @staticmethod
    def _final_txt_path(audio_path):
        path = Path(audio_path)
        if path.suffix == ".wav":
            return Path(str(path) + ".txt")  # file.wav.txt
        return path.with_suffix(".txt")

    @staticmethod
    def _final_srt_path(audio_path):
        path = Path(audio_path)
        if path.suffix == ".wav":
            return Path(str(path) + ".srt")  # file.wav.srt
        return path.with_suffix(".srt")

    @staticmethod
    def _srt_path_for_txt(txt_path):
        txt_path = Path(txt_path)
        name = str(txt_path)
        if name.endswith(".txt"):
            return Path(name[:-4] + ".srt")
        return txt_path.with_suffix(".srt")

    @staticmethod
    def _read_text(path):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                return handle.read()
        except Exception:
            return ""

    @staticmethod
    def _seconds_to_srt_time(seconds):
        if seconds is None or seconds < 0:
            seconds = 0.0
        total_ms = int(round(float(seconds) * 1000.0))
        hours, rem = divmod(total_ms, 3600 * 1000)
        minutes, rem = divmod(rem, 60 * 1000)
        secs, millis = divmod(rem, 1000)
        return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"

    @classmethod
    def _shift_srt_content(cls, content, offset_seconds):
        if not content or not content.strip():
            return ""
        offset = float(offset_seconds or 0.0)
        lines = content.replace("\r\n", "\n").split("\n")
        out = []
        time_re = re.compile(
            r"(\d{2}:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,.]\d{3})"
        )
        for line in lines:
            match = time_re.match(line.strip())
            if match:
                start = cls._srt_time_to_seconds(match.group(1)) + offset
                end = cls._srt_time_to_seconds(match.group(2)) + offset
                out.append(
                    f"{cls._seconds_to_srt_time(start)} --> {cls._seconds_to_srt_time(end)}"
                )
            else:
                out.append(line)
        return "\n".join(out)

    @staticmethod
    def _renumber_srt_blocks(content, start_index=1):
        """Return (list_of_block_strings, next_index)."""
        blocks = []
        index = start_index
        raw = content.replace("\r\n", "\n").strip()
        if not raw:
            return blocks, index
        for block in raw.split("\n\n"):
            lines = [line for line in block.split("\n") if line.strip() != "" or True]
            # drop empty-only blocks
            nonempty = [line for line in block.split("\n") if line.strip()]
            if len(nonempty) < 2:
                continue
            timing_idx = 1 if len(nonempty) > 1 and "-->" in nonempty[1] else (
                0 if "-->" in nonempty[0] else -1
            )
            if timing_idx == -1:
                continue
            timing = nonempty[timing_idx]
            text_lines = nonempty[timing_idx + 1 :]
            if not text_lines:
                continue
            block_text = f"{index}\n{timing}\n" + "\n".join(text_lines)
            blocks.append(block_text)
            index += 1
        return blocks, index

    def _merge_timestamped_segments(self, existing, incoming, owned_start):
        """Merge a chunk while dropping timestamp/text duplicates in its overlap."""
        merged = [dict(segment) for segment in existing]
        boundary_limit = float(owned_start) + self.chunk_overlap_seconds + 2.0
        repeat_norm = ""
        repeat_count = 0
        repeat_end = -1.0
        for prior in reversed(merged):
            prior_norm = self._normalize_overlap_text(prior.get("text") or "")
            if not repeat_norm:
                repeat_norm = prior_norm
                repeat_end = float(prior.get("end") or prior.get("start") or 0.0)
                repeat_count = 1
            elif prior_norm == repeat_norm:
                repeat_count += 1
            else:
                break
        for raw_segment in incoming:
            segment = dict(raw_segment)
            start = float(segment.get("start") or 0.0)
            end = float(segment.get("end") or start)
            text = str(segment.get("text") or "").strip()
            midpoint = start + max(0.0, end - start) / 2.0
            if (
                not text
                or (
                    float(owned_start) > 0
                    and midpoint < float(owned_start) - 0.01
                )
            ):
                continue

            normalized = self._normalize_overlap_text(text)
            duplicate = False
            if float(owned_start) > 0 and start <= boundary_limit:
                for prior in reversed(merged[-8:]):
                    prior_text = self._normalize_overlap_text(prior.get("text") or "")
                    if normalized != prior_text:
                        continue
                    prior_start = float(prior.get("start") or 0.0)
                    prior_end = float(prior.get("end") or prior_start)
                    if start <= prior_end + 2.0 and end >= prior_start - 2.0:
                        duplicate = True
                        break
            if not duplicate:
                if normalized and normalized == repeat_norm and start <= repeat_end + 2.0:
                    repeat_count += 1
                    repeat_end = max(repeat_end, end)
                else:
                    repeat_norm = normalized
                    repeat_count = 1
                    repeat_end = end
                if repeat_count > 2:
                    duplicate = True
                    self.last_suppressed_repeat_segments += 1
            if not duplicate:
                segment["start"] = start
                segment["end"] = max(start, end)
                segment["text"] = text
                merged.append(segment)
        merged.sort(key=lambda item: (float(item.get("start") or 0.0), float(item.get("end") or 0.0)))
        return merged

    @classmethod
    def _merge_text_overlap(cls, accumulated, next_text, max_words=80):
        """Fallback de-duplication for Whisper builds that do not emit SRT."""
        left = str(accumulated or "").strip()
        right = str(next_text or "").strip()
        if not left:
            return right
        if not right:
            return left
        left_words = left.split()
        right_words = right.split()
        limit = min(max_words, len(left_words), len(right_words))
        overlap = 0
        for size in range(limit, 0, -1):
            left_norm = [cls._normalize_overlap_text(word) for word in left_words[-size:]]
            right_norm = [cls._normalize_overlap_text(word) for word in right_words[:size]]
            if left_norm == right_norm:
                overlap = size
                break
        remainder = " ".join(right_words[overlap:]).strip()
        return f"{left}\n{remainder}".strip() if remainder else left

    @staticmethod
    def _normalize_overlap_text(text):
        return re.sub(r"[^\w]+", " ", str(text).casefold()).strip()

    @classmethod
    def _segments_to_srt(cls, segments):
        blocks = []
        for index, segment in enumerate(segments or [], start=1):
            text = str(segment.get("text") or "").strip()
            if not text:
                continue
            start = cls._seconds_to_srt_time(float(segment.get("start") or 0.0))
            end = cls._seconds_to_srt_time(float(segment.get("end") or 0.0))
            blocks.append(f"{index}\n{start} --> {end}\n{text}")
        return "\n\n".join(blocks).strip() + ("\n" if blocks else "")

    def _cli_supports_option(self, option):
        help_text = self._get_cli_help()
        options = set()
        for line in help_text.splitlines():
            line = line.strip()
            if not line or not line.startswith("-"):
                continue
            head = line.split("[")[0].strip()
            parts = [part.strip() for part in head.split(",") if part.strip()]
            for part in parts:
                token = part.split()[0]
                if token.startswith("-"):
                    options.add(token)
        return option in options

    def _get_cli_help(self):
        if self.cli_path in self._cli_help_cache:
            self._last_cli_help_error = None
            return self._cli_help_cache[self.cli_path]
        if self._in_transcribe_run and self._run_cli_help_checked:
            return self._run_cli_help
        if self._in_transcribe_run:
            self._run_cli_help_checked = True
            self._run_cli_help = ""
        if self.cancel_check():
            self._last_cli_help_error = "cancelado ao consultar whisper-cli -h"
            return ""
        import threading

        proc = None
        stdout_chunks = []
        stderr_chunks = []
        try:
            proc = subprocess.Popen(
                [self.cli_path, "-h"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=self._build_subprocess_env(),
                **new_process_group_kwargs(),
            )
            if not register_child(proc):
                self._last_cli_help_error = "cancelado ao consultar whisper-cli -h"
                return ""

            def _drain(stream, sink):
                try:
                    if stream is not None:
                        sink.append(stream.read())
                except Exception:
                    pass

            t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
            t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
            t_out.start()
            t_err.start()

            deadline = time.monotonic() + float(self._cli_help_timeout)
            while proc.poll() is None:
                if self.cancel_check():
                    stop_child(proc)
                    self._last_cli_help_error = "cancelado ao consultar whisper-cli -h"
                    return ""
                rem = deadline - time.monotonic()
                if rem <= 0:
                    stop_child(proc)
                    self._last_cli_help_error = "tempo limite excedido (>5s) ao consultar whisper-cli -h"
                    return ""
                try:
                    proc.wait(timeout=min(0.05, rem))
                    break
                except subprocess.TimeoutExpired:
                    continue

            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            returncode = proc.wait()
            help_text = "".join(stdout_chunks) + "".join(stderr_chunks)
        except Exception as exc:
            self._last_cli_help_error = f"erro ao consultar whisper-cli -h: {exc}"
            return ""
        finally:
            if proc is not None:
                try:
                    if proc.poll() is None:
                        stop_child(proc)
                finally:
                    unregister_child(proc)

        has_options = any(
            line.strip().startswith("-") for line in help_text.splitlines() if line.strip()
        )
        if not help_text.strip() or (returncode != 0 and not has_options):
            self._last_cli_help_error = (
                f"whisper-cli -h falhou (código {returncode}) sem lista de opções"
            )
            return ""

        self._last_cli_help_error = None
        self._cli_help_cache[self.cli_path] = help_text
        if self._in_transcribe_run:
            self._run_cli_help = help_text
        return help_text

    def _build_subprocess_env(self):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"

        library_paths = []

        cli_dir = self._cli_directory()
        if cli_dir:
            library_paths.append(str(cli_dir))

        library_paths.extend(self._cuda_library_paths(env))

        current = env.get("LD_LIBRARY_PATH")
        if current:
            library_paths.extend(path for path in current.split(os.pathsep) if path)

        if library_paths:
            env["LD_LIBRARY_PATH"] = os.pathsep.join(dict.fromkeys(library_paths))

        return env

    @staticmethod
    def _cuda_library_paths(env):
        candidates = []

        for variable in ("CUDA_HOME", "CUDA_PATH"):
            cuda_root = env.get(variable)
            if cuda_root:
                candidates.append(Path(cuda_root).expanduser() / "lib64")

        candidates.extend(
            [
                Path("/usr/local/cuda/lib64"),
                Path.home() / ".local/cuda-12.4/lib64",
                Path.home() / ".local/cuda-toolkit-12.4/usr/lib/x86_64-linux-gnu",
            ]
        )

        return [str(path.resolve()) for path in candidates if path.exists()]

    def _cli_directory(self):
        if not self.cli_path:
            return None

        cli_path = Path(str(self.cli_path)).expanduser()
        if cli_path.parent == Path("."):
            return None
        return cli_path.resolve().parent

    @staticmethod
    def _create_temp_error_file():
        handle, path = tempfile.mkstemp(prefix="whisper_err_", suffix=".log")
        os.close(handle)
        return path

    @staticmethod
    def _read_error_file(path):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                return handle.read().strip()
        except Exception:
            return ""

    def _log_transcription_error(self, summary, comando, audio_path, diretorio_saida, stderr_output):
        stderr_text = stderr_output.strip() if stderr_output else "(sem detalhes no stderr)"
        command_str = " ".join(str(part) for part in comando)
        self.last_error = stderr_text

        self._log(f"❌ Erro Whisper: {stderr_text}")
        self._log(f"ℹ️ {summary}")
        self._log(f"ℹ️ Comando: {command_str}")
        self._log(f"ℹ️ Audio: {audio_path}")
        self._log(f"ℹ️ Diretório: {diretorio_saida}")

    @staticmethod
    def _load_segments_for(txt_path):
        srt_path = (
            Path(str(txt_path)[:-4] + ".srt")
            if str(txt_path).endswith(".txt")
            else Path(txt_path).with_suffix(".srt")
        )
        if not srt_path.exists():
            return None
        try:
            with open(srt_path, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except Exception:
            return None
        return Transcriber._parse_srt(content)

    @staticmethod
    def _parse_srt(content):
        segments = []
        for block in content.replace("\r\n", "\n").strip().split("\n\n"):
            lines = [line for line in block.split("\n") if line.strip()]
            if len(lines) < 2:
                continue
            timing_idx = 1 if "-->" in lines[1] else (0 if "-->" in lines[0] else -1)
            if timing_idx == -1:
                continue
            try:
                start_str, end_str = [part.strip() for part in lines[timing_idx].split("-->")]
            except ValueError:
                continue
            text = " ".join(lines[timing_idx + 1 :]).strip()
            segments.append(
                {
                    "start": Transcriber._srt_time_to_seconds(start_str),
                    "end": Transcriber._srt_time_to_seconds(end_str),
                    "text": text,
                }
            )
        return segments or None

    @staticmethod
    def _srt_time_to_seconds(timestamp):
        try:
            hms, _, millis = timestamp.partition(",")
            if not millis:
                hms, _, millis = timestamp.partition(".")
            hours, minutes, seconds = hms.split(":")
            return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + int(millis or 0) / 1000.0
        except Exception:
            return 0.0

    @staticmethod
    def _estimate_percent(elapsed, duration):
        if not duration:
            return 0
        percent = int((elapsed / duration) * 100)
        return min(99, max(0, percent))

    @staticmethod
    def _format_elapsed(seconds):
        minutes = int(seconds // 60)
        secs = int(seconds % 60)
        return f"{minutes:02d}:{secs:02d}"
