import hashlib
import os
import re
import select
import subprocess
import tempfile
import time
import wave
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from utils.runtime_stats import new_process_group_kwargs, register_child, stop_child, unregister_child


ASR_PREPROCESS_PRESETS = {
    "off": None,
    "light": "highpass=f=80,lowpass=f=7600,loudnorm=I=-16:TP=-1.5:LRA=11",
    "speech": "highpass=f=100,lowpass=f=7000,afftdn=nr=12:nf=-25,dynaudnorm=f=150:g=15",
}

VALID_ASR_PRESETS = frozenset(ASR_PREPROCESS_PRESETS.keys())


def normalize_asr_preprocess_preset(value: Optional[str]) -> str:
    """Normalize legacy/invalid values to a valid preset (default off)."""
    if value is None:
        return "off"
    key = str(value).strip().lower()
    if key in VALID_ASR_PRESETS:
        return key
    return "off"


@dataclass(frozen=True)
class AudioPreprocessResult:
    path: str
    requested_preset: str
    applied_preset: str
    filter_graph: Optional[str]
    fallback_reason: Optional[str]
    source_audio_hash: str
    audio_hash: str


class AudioProcessor:
    def __init__(self, ffmpeg_path="ffmpeg", logger=None, progress_callback=None, cancel_check=None):
        self.ffmpeg_path = ffmpeg_path
        self.logger = logger
        self.progress_callback = progress_callback
        self.cancel_check = cancel_check or (lambda: False)
        self.last_error = None

    def _log(self, message):
        if self.logger:
            self.logger(message)

    def _progress(self, message):
        if self.progress_callback:
            self.progress_callback(message)

    @staticmethod
    def sha256_file(path: str, chunk_size: int = 1024 * 1024) -> str:
        hasher = hashlib.sha256()
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                hasher.update(chunk)
        return hasher.hexdigest()

    @staticmethod
    def validate_asr_wav(path: str) -> bool:
        """True when path is PCM s16le mono 16 kHz with at least one frame."""
        try:
            with wave.open(path, "rb") as wav_file:
                if wav_file.getsampwidth() != 2:
                    return False
                if wav_file.getnchannels() != 1:
                    return False
                if wav_file.getframerate() != 16000:
                    return False
                if wav_file.getnframes() <= 0:
                    return False
            return True
        except Exception:
            return False

    def preprocess_for_asr(
        self,
        audio_path: str,
        preset: str = "off",
        *,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> AudioPreprocessResult:
        """
        Apply FFmpeg ASR preprocess presets atomically on the work WAV.

        - off: same path, no FFmpeg, bytes unchanged, hashes equal
        - light/speech: temp in same dir → validate → os.replace
        - speech failure falls back to light; light failure keeps original
        """
        audio_path = str(audio_path)
        requested = normalize_asr_preprocess_preset(preset)
        source_hash = self.sha256_file(audio_path)

        if requested == "off":
            return AudioPreprocessResult(
                path=audio_path,
                requested_preset="off",
                applied_preset="off",
                filter_graph=None,
                fallback_reason=None,
                source_audio_hash=source_hash,
                audio_hash=source_hash,
            )

        chain = ["speech", "light"] if requested == "speech" else ["light"]
        last_reason = None

        for attempt in chain:
            if cancel_check and cancel_check():
                self._log("⚠️ ASR preprocess cancelado; mantendo WAV original")
                return AudioPreprocessResult(
                    path=audio_path,
                    requested_preset=requested,
                    applied_preset="off",
                    filter_graph=None,
                    fallback_reason="cancelled",
                    source_audio_hash=source_hash,
                    audio_hash=source_hash,
                )

            graph = ASR_PREPROCESS_PRESETS[attempt]
            ok, reason = self._run_preprocess_graph(audio_path, graph, cancel_check=cancel_check)
            if ok:
                audio_hash = self.sha256_file(audio_path)
                fallback_reason = None
                if attempt != requested:
                    fallback_reason = last_reason or f"fallback_to_{attempt}"
                self._progress(
                    {
                        "stage": "audio_preprocess",
                        "requested_preset": requested,
                        "applied_preset": attempt,
                        "fallback_reason": fallback_reason,
                    }
                )
                return AudioPreprocessResult(
                    path=audio_path,
                    requested_preset=requested,
                    applied_preset=attempt,
                    filter_graph=graph,
                    fallback_reason=fallback_reason,
                    source_audio_hash=source_hash,
                    audio_hash=audio_hash,
                )
            last_reason = reason or f"{attempt}_failed"
            self._log(f"⚠️ ASR preprocess '{attempt}' falhou: {last_reason}")

        self._progress(
            {
                "stage": "audio_preprocess",
                "requested_preset": requested,
                "applied_preset": "off",
                "fallback_reason": last_reason,
            }
        )
        try:
            size_mb = round(os.path.getsize(audio_path) / (1024 * 1024), 2)
        except OSError:
            size_mb = 0.0
        self._progress(
            {
                "stage": "conversion",
                "percent": 100,
                "indeterminate": False,
                "preserved_original": True,
                "format": "Áudio original mantido",
                "speed": "-",
                "size_mb": size_mb,
                "message": "Pré-processamento falhou — áudio original mantido",
            }
        )
        return AudioPreprocessResult(
            path=audio_path,
            requested_preset=requested,
            applied_preset="off",
            filter_graph=None,
            fallback_reason=last_reason,
            source_audio_hash=source_hash,
            audio_hash=source_hash,
        )

    def _run_preprocess_graph(
        self,
        audio_path: str,
        filter_graph: str,
        *,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> tuple:
        """Run one FFmpeg graph into a temp file; replace only after validation.

        Returns (success: bool, reason: str|None).
        """
        work = Path(audio_path)
        tmp_path = work.with_name(f"{work.stem}.asrprep.tmp{work.suffix or '.wav'}")
        # Always use .wav suffix for temp clarity
        if tmp_path.suffix.lower() != ".wav":
            tmp_path = work.with_name(f"{work.stem}.asrprep.tmp.wav")
        tmp_path = Path(str(tmp_path))

        command = [
            self.ffmpeg_path,
            "-y",
            "-i",
            audio_path,
            "-af",
            filter_graph,
            "-acodec",
            "pcm_s16le",
            "-ar",
            "16000",
            "-ac",
            "1",
            str(tmp_path),
        ]

        effective_cancel = cancel_check or self.cancel_check
        err_tmp = None
        process = None
        try:
            if effective_cancel():
                return False, "cancelled"

            self._progress(
                {
                    "stage": "audio_preprocess",
                    "message": "Pré-processando áudio para ASR...",
                    "filter_graph": filter_graph,
                }
            )
            self._progress(
                {
                    "stage": "conversion",
                    "percent": 0,
                    "indeterminate": True,
                    "format": "Pré-processamento ASR",
                    "speed": "-",
                    "size_mb": 0,
                    "message": "Pré-processando áudio para ASR...",
                }
            )
            fd, err_tmp = tempfile.mkstemp(prefix="asrprep_err_", suffix=".log")
            os.close(fd)
            with open(err_tmp, "wb") as err_fh:
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.DEVNULL,
                    stderr=err_fh,
                    cwd=str(work.parent),
                    **new_process_group_kwargs(),
                )
            if not register_child(process):
                return False, "cancelled"
            while process.poll() is None:
                if effective_cancel():
                    stop_child(process)
                    return False, "cancelled"
                try:
                    process.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    continue
            returncode = process.wait()
            try:
                stderr_text = Path(err_tmp).read_text(encoding="utf-8", errors="replace")
            except Exception:
                stderr_text = ""

            if effective_cancel():
                return False, "cancelled"

            if returncode != 0:
                self.last_error = stderr_text
                return False, (stderr_text or "ffmpeg_nonzero").strip()[:500] or "ffmpeg_nonzero"

            if not tmp_path.exists():
                return False, "output_missing"

            if not self.validate_asr_wav(str(tmp_path)):
                return False, "output_invalid"

            os.replace(str(tmp_path), audio_path)
            try:
                size_mb = round(os.path.getsize(audio_path) / (1024 * 1024), 2)
            except OSError:
                size_mb = 0.0
            self._progress(
                {
                    "stage": "conversion",
                    "percent": 100,
                    "indeterminate": False,
                    "format": "Pré-processamento ASR",
                    "speed": "-",
                    "size_mb": size_mb,
                    "message": "Pré-processamento concluído",
                }
            )
            return True, None
        except Exception as exc:
            self.last_error = str(exc)
            return False, str(exc)
        finally:
            if process is not None:
                try:
                    stop_child(process)
                finally:
                    unregister_child(process)
            if err_tmp:
                try:
                    Path(err_tmp).unlink(missing_ok=True)
                except Exception:
                    pass
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except Exception:
                pass

    @staticmethod
    def _parse_ffmpeg_timestamp(match):
        if not match:
            return None
        try:
            hours = int(match.group(1))
            minutes = int(match.group(2))
            seconds = float(match.group(3))
            return hours * 3600.0 + minutes * 60.0 + seconds
        except (TypeError, ValueError):
            return None

    def _run_ffmpeg_conversion(
        self,
        command,
        output_path,
        *,
        cwd=None,
        format_info="PCM 16kHz Mono",
        label="Convertendo áudio...",
    ):
        """Run FFmpeg via Popen, reading Duration:/time= from stderr for conversion progress."""
        if self.cancel_check():
            return False, "cancelled"

        duration_re = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
        time_re = re.compile(r"time=\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
        speed_re = re.compile(r"speed=\s*([^\s]+)")

        existed_before = bool(output_path and os.path.exists(output_path))

        self._progress(
            {
                "stage": "conversion",
                "percent": 0,
                "indeterminate": True,
                "format": format_info,
                "speed": "-",
                "size_mb": 0,
                "message": label,
            }
        )

        process = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            cwd=cwd,
            **new_process_group_kwargs(),
        )
        if not register_child(process):
            return False, "cancelled"

        duration_sec = None
        last_percent = 0
        last_emit = 0.0
        speed_str = "-"
        stderr_tail = []
        pending = b""
        cancelled = False

        try:
            stream = process.stderr
            if stream is not None:
                read_fn = getattr(stream, "read1", stream.read)
                fd = None
                try:
                    fd = stream.fileno()
                except Exception:
                    fd = None

                while True:
                    if self.cancel_check():
                        cancelled = True
                        stop_child(process)
                        break

                    if fd is not None:
                        try:
                            ready, _, _ = select.select([fd], [], [], 0.1)
                        except (OSError, ValueError):
                            ready = [fd]
                        if not ready:
                            if process.poll() is not None:
                                # Drain any final buffered bytes
                                chunk = read_fn(4096)
                                if not chunk:
                                    break
                            else:
                                continue
                        else:
                            chunk = read_fn(4096)
                            if not chunk:
                                break
                    else:
                        chunk = read_fn(4096)
                        if not chunk:
                            break

                    parts = re.split(rb"[\r\n]+", pending + chunk)
                    pending = parts.pop()
                    for raw in parts:
                        line = raw.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        if len(stderr_tail) >= 40:
                            stderr_tail.pop(0)
                        stderr_tail.append(line)

                        if duration_sec is None:
                            dur_match = duration_re.search(line)
                            parsed_dur = self._parse_ffmpeg_timestamp(dur_match)
                            if parsed_dur and parsed_dur > 0:
                                duration_sec = parsed_dur

                        spd_match = speed_re.search(line)
                        if spd_match:
                            speed_str = spd_match.group(1)

                        time_match = time_re.search(line)
                        if time_match:
                            current_sec = self._parse_ffmpeg_timestamp(time_match)
                            now = time.monotonic()
                            size_mb = 0.0
                            try:
                                if os.path.exists(output_path):
                                    size_mb = round(os.path.getsize(output_path) / (1024 * 1024), 2)
                            except OSError:
                                size_mb = 0.0

                            if duration_sec and duration_sec > 0 and current_sec is not None:
                                pct = min(99, max(last_percent, int((current_sec / duration_sec) * 100)))
                                if pct > last_percent or (now - last_emit) >= 0.25:
                                    last_percent = pct
                                    last_emit = now
                                    self._progress(
                                        {
                                            "stage": "conversion",
                                            "percent": pct,
                                            "indeterminate": False,
                                            "format": format_info,
                                            "speed": speed_str,
                                            "size_mb": size_mb,
                                            "message": label,
                                        }
                                    )
                            elif (now - last_emit) >= 0.5:
                                last_emit = now
                                self._progress(
                                    {
                                        "stage": "conversion",
                                        "percent": 0,
                                        "indeterminate": True,
                                        "format": format_info,
                                        "speed": speed_str,
                                        "size_mb": size_mb,
                                        "message": label,
                                    }
                                )

                if pending and not cancelled:
                    line = pending.decode("utf-8", errors="replace").strip()
                    if line:
                        stderr_tail.append(line)

            if cancelled or self.cancel_check():
                stop_child(process)
                if output_path and not existed_before:
                    try:
                        Path(output_path).unlink(missing_ok=True)
                    except Exception:
                        pass
                return False, "cancelled"

            returncode = process.wait()
        finally:
            if process.stderr is not None:
                try:
                    process.stderr.close()
                except Exception:
                    pass
            try:
                if process.poll() is None:
                    stop_child(process)
            finally:
                unregister_child(process)

        stderr_text = "\n".join(stderr_tail)
        if returncode == 0 and os.path.exists(output_path):
            try:
                size_mb = round(os.path.getsize(output_path) / (1024 * 1024), 2)
            except OSError:
                size_mb = 0.0
            self._progress(
                {
                    "stage": "conversion",
                    "percent": 100,
                    "indeterminate": False,
                    "format": format_info,
                    "speed": speed_str,
                    "size_mb": size_mb,
                    "message": "Concluído",
                }
            )
            return True, stderr_text

        return False, stderr_text

    def extract_audio(self, video_path, output_dir):
        video_path = str(video_path)
        output_path = str(Path(output_dir) / f"{Path(video_path).stem}.wav")

        command = [
            self.ffmpeg_path,
            "-y",
            "-i",
            video_path,
            "-vn",
            "-acodec",
            "pcm_s16le",
            "-ar",
            "16000",
            "-ac",
            "1",
            output_path,
        ]

        try:
            self._progress({"stage": "status", "message": "Extraindo audio..."})
            ok, stderr_text = self._run_ffmpeg_conversion(
                command,
                output_path,
                cwd=output_dir,
                format_info="PCM 16kHz Mono",
                label="Extraindo áudio...",
            )
            if not ok:
                self.last_error = stderr_text
                self._log(f"❌ Erro ao extrair audio: {stderr_text}")
                return None
            return output_path
        except Exception as exc:
            self.last_error = str(exc)
            self._log(f"❌ Erro ao extrair audio: {exc}")
            return None

    def normalize_audio(self, audio_path, output_dir):
        audio_path = str(audio_path)
        temp_path = str(Path(audio_path).with_suffix(".norm.wav"))

        command = [
            self.ffmpeg_path,
            "-y",
            "-i",
            audio_path,
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            temp_path,
        ]

        try:
            self._progress({"stage": "status", "message": "Normalizando audio..."})
            ok, stderr_text = self._run_ffmpeg_conversion(
                command,
                temp_path,
                cwd=output_dir,
                format_info="PCM 16kHz Mono",
                label="Normalizando áudio...",
            )
            if not ok:
                self._log(f"⚠️ Falha ao normalizar audio: {stderr_text}")
                try:
                    size_mb = round(os.path.getsize(audio_path) / (1024 * 1024), 2)
                except OSError:
                    size_mb = 0.0
                self._progress(
                    {
                        "stage": "conversion",
                        "percent": 100,
                        "indeterminate": False,
                        "preserved_original": True,
                        "format": "Áudio original mantido",
                        "speed": "-",
                        "size_mb": size_mb,
                        "message": "Normalização falhou — áudio original mantido",
                    }
                )
                return audio_path
            if os.path.exists(temp_path):
                os.replace(temp_path, audio_path)
            return audio_path
        except Exception as exc:
            self._log(f"⚠️ Falha ao normalizar audio: {exc}")
            try:
                size_mb = round(os.path.getsize(audio_path) / (1024 * 1024), 2)
            except OSError:
                size_mb = 0.0
            self._progress(
                {
                    "stage": "conversion",
                    "percent": 100,
                    "indeterminate": False,
                    "preserved_original": True,
                    "format": "Áudio original mantido",
                    "speed": "-",
                    "size_mb": size_mb,
                    "message": "Normalização falhou — áudio original mantido",
                }
            )
            return audio_path
        finally:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except Exception:
                pass

    def convert_to_wav(self, input_path, output_dir, base_name, status_message="Convertendo audio..."):
        output_path = str(Path(output_dir) / f"{base_name}.wav")
        command = [
            self.ffmpeg_path,
            "-y",
            "-i",
            input_path,
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            output_path,
        ]
        try:
            self._progress({"stage": "status", "message": status_message})
            ok, stderr_text = self._run_ffmpeg_conversion(
                command,
                output_path,
                cwd=output_dir,
                format_info="PCM 16kHz Mono",
                label=status_message,
            )
            if not ok:
                self.last_error = stderr_text
                self._log(f"❌ Erro ao converter audio: {stderr_text}")
                return None
            return output_path
        except Exception as exc:
            self.last_error = str(exc)
            self._log(f"❌ Erro ao converter audio: {exc}")
            return None

    def get_wav_duration(self, path):
        try:
            with wave.open(path, "rb") as wav_file:
                frames = wav_file.getnframes()
                rate = wav_file.getframerate()
                if rate:
                    return frames / float(rate)
        except Exception:
            return None
        return None

    @staticmethod
    def should_chunk_duration(duration, threshold_seconds=3600):
        """True when audio is long enough to require multi-pass transcription."""
        try:
            return duration is not None and float(duration) > float(threshold_seconds)
        except (TypeError, ValueError):
            return False

    @staticmethod
    def compute_chunk_ranges(duration, chunk_seconds=1800):
        """
        Return list of (start_seconds, length_seconds) covering [0, duration).

        Last chunk may be shorter than chunk_seconds. Empty if duration invalid.
        """
        try:
            duration = float(duration)
            chunk_seconds = float(chunk_seconds)
        except (TypeError, ValueError):
            return []
        if duration <= 0 or chunk_seconds <= 0:
            return []

        ranges = []
        start = 0.0
        while start < duration - 1e-9:
            length = min(chunk_seconds, duration - start)
            if length <= 0:
                break
            ranges.append((start, length))
            start += chunk_seconds
        return ranges

    def split_wav_into_chunks(
        self,
        audio_path,
        chunk_seconds,
        output_dir,
        prefix="chunk",
        overlap_seconds=0,
        prefer_silence=False,
        silence_search_seconds=15,
    ):
        """
        Split a WAV into temporary chunk WAV files with optional overlap.

        ``owned_start``/``owned_end`` describe the non-overlapping timeline
        assigned to a chunk. ``start`` may be earlier because of overlap.
        When requested, boundaries move backwards to the quietest short window
        near the nominal cut without making the owned interval longer.

        Returns dicts with path, start, length, index, owned_start, owned_end.
        Uses pure Python wave I/O (no ffmpeg) so unit tests need no FFmpeg.
        """
        audio_path = str(audio_path)
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        chunk_seconds = float(chunk_seconds)
        overlap_seconds = max(0.0, float(overlap_seconds or 0.0))
        silence_search_seconds = max(0.0, float(silence_search_seconds or 0.0))
        if chunk_seconds <= 0:
            raise ValueError("chunk_seconds must be positive")
        if overlap_seconds >= chunk_seconds:
            raise ValueError("overlap_seconds must be smaller than chunk_seconds")

        chunks = []
        try:
            with wave.open(audio_path, "rb") as source:
                rate = source.getframerate()
                nchannels = source.getnchannels()
                sampwidth = source.getsampwidth()
                total_frames = source.getnframes()
                duration = total_frames / float(rate) if rate else 0.0
                owned_start = 0.0
                index = 0

                while owned_start < duration - 1e-9:
                    nominal_end = min(duration, owned_start + chunk_seconds)
                    owned_end = nominal_end
                    if (
                        prefer_silence
                        and nominal_end < duration
                        and sampwidth == 2
                        and silence_search_seconds > 0
                    ):
                        search_start = max(
                            owned_start + min(1.0, chunk_seconds / 4.0),
                            nominal_end - silence_search_seconds,
                        )
                        quiet = self._quietest_boundary(
                            source,
                            rate=rate,
                            channels=nchannels,
                            start_seconds=search_start,
                            end_seconds=nominal_end,
                        )
                        if quiet is not None and quiet > owned_start:
                            owned_end = quiet

                    physical_start = (
                        owned_start
                        if index == 0
                        else max(0.0, owned_start - overlap_seconds)
                    )
                    start_frame = max(0, int(round(physical_start * rate)))
                    end_frame = min(total_frames, int(round(owned_end * rate)))
                    to_read = max(0, end_frame - start_frame)
                    source.setpos(start_frame)
                    data = source.readframes(to_read)
                    if not data:
                        break

                    length_sec = to_read / float(rate) if rate else 0.0
                    chunk_path = output_dir / f"{prefix}_{index:03d}.wav"

                    with wave.open(str(chunk_path), "wb") as dest:
                        dest.setnchannels(nchannels)
                        dest.setsampwidth(sampwidth)
                        dest.setframerate(rate)
                        dest.writeframes(data)

                    chunks.append(
                        {
                            "path": str(chunk_path),
                            "start": physical_start,
                            "length": length_sec,
                            "index": index,
                            "owned_start": owned_start,
                            "owned_end": owned_end,
                        }
                    )
                    owned_start = owned_end
                    index += 1
        except Exception as exc:
            self.last_error = str(exc)
            self._log(f"❌ Erro ao fatiar audio: {exc}")
            for item in chunks:
                try:
                    os.remove(item["path"])
                except Exception:
                    pass
            raise

        return chunks

    @staticmethod
    def _quietest_boundary(
        source,
        rate,
        channels,
        start_seconds,
        end_seconds,
        window_seconds=0.25,
    ):
        """Return the center of the lowest-energy 16-bit PCM window."""
        if rate <= 0 or channels <= 0 or end_seconds <= start_seconds:
            return None
        start_frame = max(0, int(round(start_seconds * rate)))
        end_frame = min(source.getnframes(), int(round(end_seconds * rate)))
        if end_frame <= start_frame:
            return None

        original_pos = source.tell()
        try:
            source.setpos(start_frame)
            samples = array("h", source.readframes(end_frame - start_frame))
        finally:
            source.setpos(original_pos)
        if not samples:
            return None

        window_samples = max(channels, int(round(rate * channels * window_seconds)))
        step = max(channels, window_samples // 2)
        best_offset = None
        best_energy = None
        limit = max(1, len(samples) - window_samples + 1)
        for offset in range(0, limit, step):
            window = samples[offset : offset + window_samples]
            if not window:
                continue
            energy = sum(abs(value) for value in window) / len(window)
            if (
                best_energy is None
                or energy < best_energy
                or (energy == best_energy and (best_offset is None or offset > best_offset))
            ):
                best_energy = energy
                best_offset = offset
        if best_offset is None:
            return None
        center_frames = (best_offset + window_samples / 2.0) / channels
        return start_seconds + center_frames / rate

    @staticmethod
    def cleanup_chunk_artifacts(chunk_paths):
        """Remove chunk WAVs and typical whisper outputs next to them."""
        for path in chunk_paths or []:
            base = Path(path)
            candidates = [
                base,
                base.with_suffix(".wav.txt") if base.suffix == ".wav" else base.with_suffix(".txt"),
                Path(str(base) + ".txt"),
                Path(str(base) + ".srt"),
                base.with_suffix(".txt"),
                base.with_suffix(".srt"),
                Path(str(base) + ".wav.txt"),
                Path(str(base) + ".wav.srt"),
            ]
            # Also common whisper naming: file.wav.txt when input is file.wav
            if base.suffix == ".wav":
                candidates.append(Path(str(base) + ".txt"))
                candidates.append(Path(str(base) + ".srt"))
            seen = set()
            for candidate in candidates:
                key = str(candidate)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    if candidate.exists() and candidate.is_file():
                        candidate.unlink()
                except Exception:
                    pass
