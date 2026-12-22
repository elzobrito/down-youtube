import os
import time
from pathlib import Path
from typing import Any, Optional, cast
from urllib.parse import urlparse
import yt_dlp

from core.download_process import (
    DownloadSubprocessCancelled,
    DownloadSubprocessChanged,
    DownloadSubprocessError,
    DownloadSubprocessPaused,
    apply_cookies,
    run_ytdlp_subprocess,
    sanitize_cookies_text,
)
from core.url_resolver import is_youtube_url


# Compatible preset (legacy): favors MP4 merge for easy playback.
VIDEO_FORMAT_COMPAT = "bestvideo+bestaudio/best"
# Best-effort max quality: any codec pair, prefer pure best streams.
VIDEO_FORMAT_BEST = "bv*+ba/b"

# Audio-only presets
AUDIO_FORMAT_COMPAT = "bestaudio/best"
AUDIO_FORMAT_BEST = "ba/b"


class DownloadCancelled(Exception):
    """Raised inside yt-dlp hooks when a download is cancelled."""


class DownloadPaused(Exception):
    """The download was stopped to be resumed later."""


class QualityLimitError(Exception):
    """No format fits the chosen limit and the user did not accept a higher one."""


class Downloader:
    def __init__(self, progress_callback=None, logger=None, cancel_check=None):
        self.progress_callback = progress_callback
        self._tracks = {}
        self.outputs = None
        self.logger = logger
        self.cancel_check = cancel_check or (lambda: False)
        self.cancelled = False
        self.last_error = None
        self.last_failure_stage = None
        self.last_info = None
        # High-quality archive path (m4a/opus/…) when best audio download keeps original
        self.last_archive_audio_path = None
        # Chosen by the job: strict height limit and who to ask when nothing fits it.
        self.max_height = None
        self.confirm_above_limit = None
        self._seen_files = set()
        self._seen_video_ids = set()
        # Set together by the job when its download can be paused (a core PausedDownload).
        self.partial = None
        self.pause_check = lambda: False
        self.paused = False
        self._reset_resume()

    def _reset_resume(self):
        self.paused = False
        self._current = None  # file being downloaded now
        self._identity = {}  # file name -> how to recognize it later; None: cannot be resumed
        self._restored = []
        self._known = {}  # identities noted when the download was paused
        self._resume_len = {}
        self._last_progress = None

    def _on_resumable(self, filename: str, identity: Optional[dict]) -> None:
        self._identity[Path(filename).name] = identity
        # The answer comes after the first progress event, and the next one may take a while.
        if self.pausable and self.progress_callback and self._last_progress:
            self.progress_callback(dict(self._last_progress, pausable=True))

    @property
    def pausable(self) -> bool:
        return bool(self.partial and self._current and self._identity.get(Path(self._current).name))

    @staticmethod
    def _is_postprocessing_error(exc: BaseException) -> bool:
        """True when yt-dlp raised a PostProcessingError directly, via subprocess, or wrapped in DownloadError."""
        if isinstance(exc, DownloadSubprocessError):
            return bool(exc.is_postprocessing or exc.stage == "conversion")
        pp_cls = getattr(getattr(yt_dlp, "utils", None), "PostProcessingError", None)
        if pp_cls is None:
            return False
        if isinstance(exc, pp_cls):
            return True
        exc_info = getattr(exc, "exc_info", None)
        if isinstance(exc_info, tuple) and len(exc_info) >= 2 and isinstance(exc_info[1], pp_cls):
            return True
        cause = getattr(exc, "__cause__", None)
        if isinstance(cause, pp_cls):
            return True
        return False

    @staticmethod
    def _resolve_requested_wav(info, output_dir: Path, video_id: str) -> Optional[Path]:
        """Resolve extracted WAV from info['requested_downloads'][0]['filepath'] or {video_id}.wav."""
        if isinstance(info, dict):
            req = info.get("requested_downloads")
            if isinstance(req, list) and req and isinstance(req[0], dict):
                fp = req[0].get("filepath")
                if fp:
                    cand = Path(fp)
                    if cand.exists() and cand.is_file():
                        return cand
                    if cand.suffix.lower() != ".wav":
                        wav_cand = cand.with_suffix(".wav")
                        if wav_cand.exists() and wav_cand.is_file():
                            return wav_cand
        fallback = output_dir / f"{video_id}.wav"
        if fallback.exists() and fallback.is_file():
            return fallback
        return None

    def _log(self, message):
        if self.logger:
            self.logger(message)

    @staticmethod
    def video_format_spec(best_quality=False, max_height=None):
        """
        Return yt-dlp format string for video downloads.

        max_height is strict: formats above it, or of unknown height, never match.

        best_quality=True  -> highest available video+audio (any codec).
        best_quality=False -> legacy compatible pair (typically MP4 merge).
        """
        if max_height:
            limit = f"[height<={int(max_height)}]"
            if best_quality:
                return f"bv*{limit}+ba/b{limit}"
            return f"bestvideo{limit}+bestaudio/best{limit}"
        return VIDEO_FORMAT_BEST if best_quality else VIDEO_FORMAT_COMPAT

    @staticmethod
    def video_merge_format(best_quality=False):
        """Best quality may need MKV to avoid forced re-encode of AV1/VP9 into MP4."""
        return "mkv" if best_quality else "mp4"

    @staticmethod
    def audio_format_spec(best_quality=False):
        """bestaudio/best (compat) vs ba/b (prefer pure best audio stream)."""
        return AUDIO_FORMAT_BEST if best_quality else AUDIO_FORMAT_COMPAT

    @staticmethod
    def audio_format_sort(best_quality=False):
        """Prefer higher bitrate / sample rate when maximizing archive quality."""
        if best_quality:
            return ["abr", "asr"]
        return None

    @staticmethod
    def uses_youtube_extractor(url: str) -> bool:
        """Identify YouTube URLs for site-specific error handling."""
        return is_youtube_url(url or "")

    @staticmethod
    def resolve_source_site(info: Optional[dict], url: str = "") -> str:
        """Prefer yt-dlp extractor_key; fall back to host or 'unknown' (not always youtube).

        YouTube extractor variants (Youtube, youtube:tab, YoutubeYtBe, …) and
        hosts collapse to the canonical key 'youtube' so identity is stable.
        """
        from database import normalize_source_site

        return normalize_source_site(info=info, url=url)

    def _common_http_headers(self):
        return {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-us,en;q=0.5",
        }

    def _format_download_error(self, url: str, exc: BaseException) -> str:
        msg = str(exc).strip() or type(exc).__name__
        if self.uses_youtube_extractor(url):
            return f"Erro no download (YouTube/yt-dlp): {msg}"
        return (
            f"Erro no download multi-site (yt-dlp): {msg}. "
            "Site pode não ser suportado, exigir cookies ou estar indisponível."
        )

    @staticmethod
    def _snapshot_dir_entries(directory: Path) -> set:
        try:
            return {p.resolve() for p in directory.iterdir()}
        except OSError:
            return set()

    def _cleanup_cancelled_attempt(self, output_dir: Path, pre_existing: set, video_id: Optional[str] = None) -> None:
        """Remove ONLY files created by THIS attempt for THIS video, never touching pre-existing or unrelated files."""
        for entry in self._attempt_files(output_dir, pre_existing, video_id):
            try:
                entry.unlink()
            except OSError:
                pass

    def _attempt_files(self, output_dir: Path, pre_existing: set, video_id: Optional[str] = None) -> list:
        ids = set(self._seen_video_ids)
        if video_id:
            ids.add(str(video_id))
        seen_names = set()
        for raw_path in list(self._seen_files):
            try:
                p = Path(raw_path)
                seen_names.add(p.name)
                if p.name.endswith(".part"):
                    seen_names.add(p.name[:-5])
            except Exception:
                pass
        try:
            entries = list(output_dir.iterdir())
        except OSError:
            return []
        found = []
        for entry in entries:
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if resolved in pre_existing or not entry.is_file():
                continue
            name = entry.name
            belongs = False
            if any(name == sn or name.startswith(sn + ".") or name.startswith(sn + "-Frag") for sn in seen_names):
                belongs = True
            elif any(name.startswith(f"{vid}.") for vid in ids if vid):
                belongs = True
            if belongs:
                found.append(entry)
        return found

    def _restore_partial(self, output_dir: Path) -> None:
        if self.partial is None or not self.partial.exists():
            return
        self._restored, self._known = self.partial.restore(output_dir)
        if not self._restored:
            self._log("⚠️ O trecho já baixado não pôde ser aproveitado. Recomeçando o download.")
            return
        for path in self._restored:
            self._seen_files.add(str(path))
        self._log(f"▶️ Retomando o download: {self._restored_mb():.1f} MB já baixados.")

    def _to_resume(self) -> dict:
        """What the yt-dlp process must compare with the server before using."""
        files = {}
        for path in self._restored:
            if path.exists():
                name = path.name.removesuffix(".part")
                files[name] = {**self._known.get(name, {}), "bytes": path.stat().st_size, "whole": name == path.name}
        self._resume_len = {name: item["bytes"] for name, item in files.items() if not item["whole"]}
        return files

    def _forget_restored(self) -> None:
        for path in self._restored:
            path.unlink(missing_ok=True)
            path.with_name(path.name.removesuffix(".part")).unlink(missing_ok=True)
        self._restored, self._known, self._identity = [], {}, {}

    def _restored_mb(self) -> float:
        return sum(p.stat().st_size for p in self._restored if p.exists()) / (1024 ** 2)

    def _pause_attempt(self, output_dir: Path, pre_existing: set) -> None:
        self.paused = True
        self.last_failure_stage = None
        self.last_error = None
        files = self._attempt_files(output_dir, pre_existing)
        known = {name: item for name, item in {**self._known, **self._identity}.items() if item}
        try:
            size = self.partial.save(output_dir, files, known)
            self._log(f"⏸️ Download pausado: {size / (1024 ** 2):.1f} MB guardados.")
        except OSError as exc:
            self._cleanup_cancelled_attempt(output_dir, pre_existing)
            self._log(f"⚠️ Não foi possível guardar o trecho baixado ({exc}). O download recomeçará do início.")

    def _drop_restored(self, *keep) -> None:
        """After success: what was restored and not used (the site offered another format)."""
        kept = {Path(p).name for p in keep if p}
        for path in self._restored:
            if path.name not in kept:
                path.unlink(missing_ok=True)

    def _check_resumed(self, d: dict) -> None:
        name = Path(str(d.get("filename") or "")).name
        resumed = self._resume_len.pop(name, None)
        if resumed is not None and (d.get("downloaded_bytes") or 0) < resumed:
            self._log("⚠️ O servidor não aceitou continuar de onde parou. Recomeçando o download.")

    def _download_info(self, url, opts):
        self._tracks.clear()
        if self.cancel_check():
            raise DownloadCancelled("Download cancelado pelo usuario")
        directory = Path(opts["outtmpl"]).parent if opts.get("outtmpl") else None

        # Strip non-serializable callbacks before sending options to subprocess via stdin JSON
        serializable_opts = {
            k: v for k, v in opts.items()
            if k not in ("progress_hooks", "match_filter", "logger")
        }

        def _on_match(ev: dict) -> None:
            vid = ev.get("id")
            if vid:
                self._seen_video_ids.add(str(vid))
            if (
                self.outputs is not None
                and directory is not None
                and not ev.get("incomplete")
                and vid
            ):
                extensions = ("wav", ev.get("ext"), serializable_opts.get("merge_output_format"))
                self.outputs.watch(*(directory / f"{vid}.{ext}" for ext in extensions if ext))

        def _on_progress(d: dict) -> None:
            self._progress_hook(d)

        def _run(options: dict):
            pause = {} if self.partial is None else {
                "pause_check": lambda: self.pausable and self.pause_check(),
                "on_resumable": self._on_resumable,
                "resume": self._to_resume(),
            }
            try:
                return run_ytdlp_subprocess(
                    "download",
                    url,
                    options,
                    cancel_check=self.cancel_check,
                    on_progress=_on_progress,
                    on_match=_on_match,
                    on_log=None,
                    retry_without_cookies=False,
                    record_in_db=True,
                    **pause,
                )
            except DownloadSubprocessPaused as exc:
                raise DownloadPaused("Download pausado") from exc
            finally:
                self._current = None

        def _download(options: dict):
            try:
                return _run(options)
            except DownloadSubprocessChanged:
                self._log("⚠️ O arquivo no site mudou ou não pôde ser conferido. Recomeçando o download.")
                self._tracks.clear()
                self._forget_restored()
                return _run(options)

        try:
            return _download(serializable_opts)
        except DownloadSubprocessCancelled as exc:
            raise DownloadCancelled("Download cancelado pelo usuario") from exc
        except DownloadCancelled:
            raise
        except DownloadSubprocessError as exc:
            if self.cancel_check():
                raise DownloadCancelled("Download cancelado pelo usuario") from exc
            if not (
                (serializable_opts.get("cookiefile") or serializable_opts.get("cookiesfrombrowser"))
                and self.uses_youtube_extractor(url)
                and "the page needs to be reloaded" in str(exc).lower()
            ):
                raise

        if self.cancel_check():
            raise DownloadCancelled("Download cancelado pelo usuario")
        self._log("⚠️ YouTube pediu recarga. Tentando uma vez sem cookies.")
        anonymous = {k: v for k, v in serializable_opts.items() if k not in ("cookiefile", "cookiesfrombrowser")}
        try:
            return _download(anonymous)
        except DownloadSubprocessCancelled as exc:
            raise DownloadCancelled("Download cancelado pelo usuario") from exc

    def download_audio(
        self,
        url,
        output_dir,
        ffmpeg_path=None,
        cookies_path=None,
        best_quality=False,
        keep_archive=False,
    ):
        """
        Download audio and produce a Whisper-ready WAV (16 kHz mono via later normalize).

        best_quality=True:
          - prefer ba/b + format_sort abr/asr
          - keep original high-quality file when keep_archive=True
          - convert a copy to WAV for transcription
        best_quality=False:
          - legacy bestaudio/best + extract to WAV (current behavior)
        """
        from core.audio import AudioProcessor

        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        self.last_error = None
        self.last_failure_stage = None
        self.last_info = None
        self.cancelled = False
        self.last_archive_audio_path = None
        self._seen_files.clear()
        self._seen_video_ids.clear()
        self._reset_resume()
        pre_existing = self._snapshot_dir_entries(output_dir)
        self._restore_partial(output_dir)

        fmt = self.audio_format_spec(best_quality)
        sort = self.audio_format_sort(best_quality)

        ydl_opts = cast(Any, {
            "format": fmt,
            "outtmpl": str(output_dir / "%(id)s.%(ext)s"),
            "noplaylist": True,
            "ffmpeg_location": ffmpeg_path,
            "quiet": True,
            "no_warnings": True,
            "progress_hooks": [self._progress_hook],
            "http_headers": self._common_http_headers(),
            "encoding": "utf-8",
        })
        if sort:
            ydl_opts["format_sort"] = sort

        if best_quality:
            site_note = "clientes automáticos do yt-dlp"
            self._log(
                f"🎧 Download de áudio em máxima qualidade "
                f"(format={fmt}, {site_note}, keep_archive={keep_archive})"
            )
            # Keep original stream; convert to WAV ourselves for Whisper.
            ydl_opts["postprocessors"] = []
        else:
            ydl_opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "wav",
                    "preferredquality": "192",
                }
            ]

        apply_cookies(ydl_opts, cookies_path)

        try:
            info = self._download_info(url, ydl_opts)
            if self.cancel_check():
                raise DownloadCancelled("Download cancelado pelo usuario")
            if isinstance(info, dict):
                self.last_info = info
            video_id = info.get("id") or info.get("display_id") or "audio"
            self._drop_restored(*(item.get("filepath") for item in info.get("requested_downloads") or []))

            if not best_quality:
                arquivo_wav = self._resolve_requested_wav(info, output_dir, video_id)
                if arquivo_wav is not None:
                    return str(arquivo_wav), info
                self.last_failure_stage = "conversion"
                self.last_error = "Arquivo WAV não encontrado após conversão"
                self._log(f"❌ {self.last_error}")
                return None, None

            # Best-quality path: locate original, convert to WAV, optional archive.
            source = self._find_downloaded_audio_source(output_dir, video_id)
            if not source:
                self.last_failure_stage = "download"
                self.last_error = "Arquivo de audio de alta qualidade nao encontrado apos download"
                self._log(f"❌ {self.last_error}")
                return None, None

            source_path = Path(source)
            # If yt-dlp already produced wav (rare), use it
            if source_path.suffix.lower() == ".wav":
                wav_path = str(source_path)
                if keep_archive:
                    self.last_archive_audio_path = wav_path
                return wav_path, info

            if self.cancel_check():
                raise DownloadCancelled("Download cancelado pelo usuario")
            audio_processor = AudioProcessor(
                ffmpeg_path=ffmpeg_path or "ffmpeg",
                logger=self.logger,
                progress_callback=self.progress_callback,
                cancel_check=self.cancel_check,
            )
            wav_path = audio_processor.convert_to_wav(
                str(source_path),
                str(output_dir),
                video_id,
                status_message="Convertendo audio HQ para WAV (Whisper)...",
            )
            if self.cancel_check():
                raise DownloadCancelled("Download cancelado pelo usuario")
            if not wav_path:
                self.last_failure_stage = "conversion"
                self.last_error = audio_processor.last_error or "Falha ao converter audio HQ para WAV"
                self._log(f"❌ {self.last_error}")
                return None, None

            if keep_archive:
                self.last_archive_audio_path = str(source_path)
                self._log(f"💾 Audio de alta qualidade preservado: {source_path.name}")
            else:
                try:
                    if source_path.exists() and source_path.resolve() != Path(wav_path).resolve():
                        source_path.unlink()
                except Exception:
                    pass

            return str(wav_path), info

        except DownloadPaused:
            self._pause_attempt(output_dir, pre_existing)
            return None, None
        except DownloadCancelled:
            self.cancelled = True
            self.last_failure_stage = None
            self.last_error = "Processamento cancelado"
            self._cleanup_cancelled_attempt(output_dir, pre_existing)
            return None, None
        except Exception as exc:
            if self.cancel_check():
                self.cancelled = True
                self.last_failure_stage = None
                self.last_error = "Processamento cancelado"
                self._cleanup_cancelled_attempt(output_dir, pre_existing)
                return None, None
            if self._restored:
                self._cleanup_cancelled_attempt(output_dir, pre_existing)
            if self._is_postprocessing_error(exc):
                self.last_failure_stage = "conversion"
                self.last_error = sanitize_cookies_text(f"Falha na conversão de áudio: {exc}", cookies_path)
            else:
                self.last_failure_stage = "download"
                self.last_error = sanitize_cookies_text(self._format_download_error(url, exc), cookies_path)
            self._log(f"❌ {self.last_error}")
            return None, None

    @staticmethod
    def _find_downloaded_audio_source(output_dir, video_id):
        output_dir = Path(output_dir)
        preferred = [".m4a", ".opus", ".webm", ".ogg", ".mp3", ".aac", ".flac", ".wav"]
        for ext in preferred:
            candidate = output_dir / f"{video_id}{ext}"
            if candidate.exists() and candidate.is_file():
                return str(candidate)
        candidates = [
            p
            for p in output_dir.glob(f"{video_id}.*")
            if p.is_file() and p.suffix.lower() not in {".part", ".ytdl", ".json"}
        ]
        if candidates:
            return str(max(candidates, key=os.path.getctime))
        return None

    def download_video(
        self,
        url,
        output_dir,
        ffmpeg_path=None,
        cookies_path=None,
        best_quality=False,
    ):
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        self.cancelled = False
        self.last_failure_stage = None
        self.last_info = None
        self._seen_files.clear()
        self._seen_video_ids.clear()
        self._reset_resume()
        pre_existing = self._snapshot_dir_entries(output_dir)
        self._restore_partial(output_dir)

        fmt = self.video_format_spec(best_quality, self.max_height)
        merge_fmt = self.video_merge_format(best_quality)

        if best_quality:
            site_note = "clientes automáticos do yt-dlp"
            self._log(
                f"📥 Download de vídeo em máxima qualidade "
                f"(format={fmt}, merge={merge_fmt}, {site_note})"
            )

        ydl_opts = cast(Any, {
            "format": fmt,
            "outtmpl": str(output_dir / "%(id)s.%(ext)s"),
            "noplaylist": True,
            "ffmpeg_location": ffmpeg_path,
            "merge_output_format": merge_fmt,
            "quiet": True,
            "no_warnings": True,
            "progress_hooks": [self._progress_hook],
            "http_headers": self._common_http_headers(),
            "encoding": "utf-8",
        })

        if apply_cookies(ydl_opts, cookies_path):
            self._log("🍪 Cookies configurados para download")

        try:
            self.last_error = None
            try:
                info = self._download_info(url, ydl_opts)
            except DownloadSubprocessError as exc:
                if not self.max_height or "requested format is not available" not in str(exc).lower():
                    raise
                accepted = bool(self.confirm_above_limit and self.confirm_above_limit(self.max_height))
                if self.cancel_check():
                    raise DownloadCancelled("Download cancelado pelo usuario") from exc
                if not accepted:
                    raise QualityLimitError(
                        f"Sem versão de até {self.max_height}p. O limite escolhido foi mantido."
                    ) from exc
                self._log(f"⚠️ Sem versão de até {self.max_height}p. Baixando a menor disponível, como autorizado.")
                ydl_opts["format"] = self.video_format_spec(best_quality)
                ydl_opts["format_sort"] = ["+res"]
                info = self._download_info(url, ydl_opts)
            if self.cancel_check():
                raise DownloadCancelled("Download cancelado pelo usuario")
            if isinstance(info, dict):
                self.last_info = info
            video_id = info.get("id") or info.get("display_id") or "video"

            found = self._find_downloaded_video(output_dir, video_id)
            if found:
                self._drop_restored(found)
                return found, info

            self.last_failure_stage = "download"
            return None, None
        except DownloadPaused:
            self._pause_attempt(output_dir, pre_existing)
            return None, None
        except DownloadCancelled:
            self.cancelled = True
            self.last_failure_stage = None
            self.last_error = "Processamento cancelado"
            self._cleanup_cancelled_attempt(output_dir, pre_existing)
            return None, None
        except Exception as exc:
            if self.cancel_check():
                self.cancelled = True
                self.last_failure_stage = None
                self.last_error = "Processamento cancelado"
                self._cleanup_cancelled_attempt(output_dir, pre_existing)
                return None, None
            if self._restored:
                self._cleanup_cancelled_attempt(output_dir, pre_existing)
            if self._is_postprocessing_error(exc):
                self.last_failure_stage = "conversion"
                self.last_error = sanitize_cookies_text(f"Falha na conversão/mesclagem de vídeo: {exc}", cookies_path)
            elif isinstance(exc, QualityLimitError):
                self.last_failure_stage = "download"
                self.last_error = str(exc)
            else:
                self.last_failure_stage = "download"
                self.last_error = sanitize_cookies_text(self._format_download_error(url, exc), cookies_path)
            self._log(f"❌ {self.last_error}")
            return None, None

    @staticmethod
    def _find_downloaded_video(output_dir, video_id):
        output_dir = Path(output_dir)
        # Prefer container expected for each mode, then any extension yt-dlp wrote.
        preferred = [".mp4", ".mkv", ".webm", ".mov", ".m4v"]
        for ext in preferred:
            candidate = output_dir / f"{video_id}{ext}"
            if candidate.exists():
                return str(candidate)

        candidates = list(output_dir.glob(f"{video_id}.*"))
        # Ignore audio-only intermediates if any remain
        audio_exts = {".m4a", ".webm", ".opus", ".ogg", ".mp3", ".wav", ".part"}
        video_like = [
            p
            for p in candidates
            if p.is_file() and p.suffix.lower() not in audio_exts
        ]
        if video_like:
            return str(max(video_like, key=os.path.getctime))
        if candidates:
            return str(max(candidates, key=os.path.getctime))
        return None

    def _progress_hook(self, d):
        # Record filenames/IDs for restricted cleanup and check cancel BEFORE returning on missing callback
        if isinstance(d, dict):
            for k in ("filename", "tmpfilename"):
                if d.get(k):
                    self._seen_files.add(str(d[k]))
            info_d = d.get("info_dict") or {}
            if isinstance(info_d, dict) and info_d:
                self.last_info = info_d
                if info_d.get("id"):
                    self._seen_video_ids.add(str(info_d["id"]))

        if self.cancel_check():
            raise DownloadCancelled("Download cancelado pelo usuario")

        self._current = str(d.get("filename") or "") if d.get("status") == "downloading" else None
        if self._current:
            self._check_resumed(d)

        if not self.progress_callback:
            return

        status = d.get("status")
        if status not in ("downloading", "finished"):
            return

        # Absolute high-water mark per format, including any resumed prefix.
        # A cache hit only reports total_bytes, never evidence of a transfer.
        info = d.get("info_dict") or {}
        key = info.get("format_id") or d.get("filename") or ""
        downloaded = d.get("downloaded_bytes") or 0
        self._tracks[key] = max(self._tracks.get(key, 0), downloaded)
        active = status == "downloading"
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        self._last_progress = {
            "stage": "download",
            "percent": self._parse_percent(d.get("_percent_str")) if active else 100,
            "speed": (d.get("_speed_str") or "-").strip() if active else "-",
            "eta": (d.get("_eta_str") or "-").strip() if active else "0s",
            "downloaded_mb": self._tracks[key] / (1024 ** 2),
            "total_mb": total / (1024 ** 2),
            "item_downloaded_bytes": sum(self._tracks.values()),
            "download_active": active,
            "pausable": self.pausable,
        }
        self.progress_callback(self._last_progress)
        if self.cancel_check():
            raise DownloadCancelled("Download cancelado pelo usuario")

    def _parse_percent(self, value):
        try:
            return int(float(str(value).replace("%", "").strip()))
        except Exception:
            return 0
