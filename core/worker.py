import os
import time
import hashlib
import urllib.parse
import uuid
from pathlib import Path

from app.captions import (
    TEXT_SOURCE_CAPTION_ONLY,
    TEXT_SOURCE_WHISPER,
    resolve_caption_for_url,
)
from app.devices import gpu_failure_reason, gpu_index
from app.interactions import (
    DEFAULT_INTERACTION_TIMEOUT_SECONDS,
    request_interaction,
)
from config import get_config
from database import (
    JobOwnershipLostError,
    get_setting,
    set_setting,
    get_latest_transcription_for_source,
    add_video,
    add_history,
    update_video_media,
    get_transcription_by_audio_hash,
    save_transcription,
)
from core.downloader import Downloader
from utils.runtime_stats import GeneratedFiles
from core.audio import AudioProcessor, normalize_asr_preprocess_preset
from core.transcriber import Transcriber
from core.streaming_downloader import StreamingDownloader
from core.download_process import BROWSER_PREFIX, PausedDownload


class TranscriberWorker:
    def __init__(
        self,
        log_callback,
        progress_callback,
        complete_callback,
        queue_status_callback=None,
        confirm_callback=None,
        job_id=None,
        executor_pid=None,
        executor_started_at=None,
        interaction_timeout=None,
    ):
        self.log = log_callback
        self.progress = progress_callback
        self.complete = complete_callback
        self.queue_status = queue_status_callback
        self.confirm = confirm_callback
        self.job_id = job_id
        self.executor_pid = executor_pid
        self.executor_started_at = executor_started_at
        self.interaction_timeout = (
            DEFAULT_INTERACTION_TIMEOUT_SECONDS
            if interaction_timeout is None
            else float(interaction_timeout)
        )
        self.running = False
        self.cancel_requested = False
        self.pause_requested = False
        self._partial = None
        self.last_error = None
        # Ordered list of {transcription_id, video_id} actually persisted this run
        self.produced_results: list = []
        # Optional freeze from app.jobs snapshot; None → read Settings each call
        self.asr_audio_preprocess = None
        self.job_options = None
        self.contract_version = 1
        self._last_preprocess = None
        self._last_item_outcome = None
        self._reset_metrics()

    def _owner_kwargs(self) -> dict:
        if self.job_id and self.executor_pid is not None and self.executor_started_at:
            return {
                "owner_job_id": self.job_id,
                "owner_executor_pid": self.executor_pid,
                "owner_executor_started_at": self.executor_started_at,
            }
        return {}

    def _add_history(self, *args, **kwargs):
        return add_history(*args, **kwargs, **self._owner_kwargs())

        # Core modules will be initialized lazily or with current settings in each process call
        # but we can also init them here if they don't hold state that changes per request (config changes need to be fetched)

    def cancelar(self):
        self.cancel_requested = True

    def pausar(self):
        """Stops the current download, keeping what was downloaded. Ignored in other stages."""
        self.pause_requested = True

    def processar_lista(self, urls, expand_watch_list=False):
        self.running = True
        self.produced_results = []
        self._reset_metrics()

        if self.cancel_requested:
            self.log("\n⚠️ Processamento cancelado pelo usuario")
            self.running = False
            if self.complete:
                self.complete()
            return {
                "success": 0,
                "failed": 0,
                "skipped": 0,
                "cancelled": True,
                "results": [],
            }

        # Expand playlists into individual watch URLs; keep noplaylist on each download
        from core.url_resolver import expand_input_urls

        cookies_path = None
        try:
            cfg0 = self._get_current_config()
            cookies_path = cfg0.get("cookies_path")
        except Exception:
            cookies_path = None

        original_count = len(urls)
        urls = expand_input_urls(
            urls,
            expand_watch_list=expand_watch_list,
            cookies_path=cookies_path,
            logger=self.log,
            cancel_check=lambda: self.cancel_requested,
        )
        if len(urls) != original_count:
            self.log(
                f"📋 Entrada expandida: {original_count} item(ns) → {len(urls)} job(s) de vídeo"
            )

        total = len(urls)
        # Only a job with a single item can stop halfway and go on later.
        self._partial = PausedDownload(self.job_id) if self.job_id and total == 1 else None
        sucesso = 0
        falha = 0
        pulado = 0

        for i, item in enumerate(urls, 1):
            if self.cancel_requested:
                self.log("\n⚠️ Processamento cancelado pelo usuario")
                break

            queue_id = None
            url = item
            item_type = None
            if isinstance(item, (tuple, list)) and len(item) >= 2:
                queue_id = item[0]
                url = item[1]
                if len(item) >= 3:
                    item_type = item[2]

            if queue_id is not None and self.queue_status:
                self.queue_status(queue_id, "processing")

            self.log(f"\n[{i}/{total}]")
            url_str = str(url).strip()
            
            # Use self._parse_local_path helper
            local_path = self._parse_local_path(url_str, item_type)
            
            self._item_index = i
            self._item_bytes = 0
            self._streaming = False
            self._last_item_outcome = None
            self._reset_item_stage_state()
            self._publish_stats()
            try:
                if local_path:
                    result = self.processar_arquivo_local(local_path)
                else:
                    result = self.processar_url(url_str)
            finally:
                self._generated_bytes = self._outputs.total(final=i == total or self.cancel_requested)
                self._publish_stats(item_finished=True)
                self._batch_bytes += self._item_bytes
                self._unknown_bytes |= self._streaming

            if result == "success":
                sucesso += 1
                if queue_id is not None and self.queue_status:
                    self.queue_status(queue_id, "done")
            elif result == "skipped":
                pulado += 1
                if queue_id is not None and self.queue_status:
                    self.queue_status(queue_id, "skipped")
            elif result == "paused" and not self.cancel_requested:
                self.running = False
                return {"success": 0, "failed": 0, "skipped": 0, "cancelled": False, "paused": True, "results": []}
            elif result == "cancelled" or self.cancel_requested:
                if queue_id is not None and self.queue_status:
                    self.queue_status(queue_id, "pending")
                break
            else:
                falha += 1
                if queue_id is not None and self.queue_status:
                    self.queue_status(queue_id, "failed")

        self.log(f"\n{'=' * 50}")
        self.log(f"📊 RESUMO: ✅ {sucesso} sucesso | ❌ {falha} falha | ⏭️ {pulado} pulado")

        self._notify(
            "Processamento Concluido",
            f"Finalizado: {sucesso} sucesso, {falha} erro(s).",
            success=(falha == 0),
        )

        self.running = False
        if self.complete:
            self.complete()

        return {
            "success": sucesso,
            "failed": falha,
            "skipped": pulado,
            "cancelled": self.cancel_requested,
            "outcome": self._last_item_outcome if total == 1 else None,
            "results": list(self.produced_results),
        }

    def _notify(self, title, message, success=True):
        """Envia notificação Windows Toast"""
        notifications_enabled = get_setting("notifications_enabled")
        self.log(f"📢 Notificação: enabled={notifications_enabled}")
        
        if notifications_enabled == "1":
            try:
                from integrations.notifications import notify_completion
                result = notify_completion(title, message, success)
                if result == True:
                    self.log(f"📢 Notificação enviada: {title}")
                elif result == False:
                    self.log("⚠️ Notificações de desktop indisponíveis (winotify/notify-send)")
                else:
                    self.log("⚠️ Erro ao enviar notificação (result=None)")
            except Exception as e:
                self.log(f"❌ Erro ao enviar notificacao: {e}")
        else:
            self.log("ℹ️ Notificações desabilitadas nas configurações")


    def processar_url(self, url):
        # 1. Check duplicates
        # A paused download was already authorized when it started.
        resuming = self._partial is not None and self._partial.exists()
        existing_url = None if resuming else get_latest_transcription_for_source(url=url)
        if existing_url:
            if not self._confirm_duplicate(
                "Transcricao existente",
                "Ja existe transcricao para esta URL. Reprocessar?",
                kind="duplicate_url",
                data={"url": url},
            ):
                if self.cancel_requested:
                    return "cancelled"
                self.log("⏭️ Transcricao existente para URL. Ignorado.")
                self._update_progress({
                    "stage": "pipeline_mode",
                    "mode": "traditional",
                    "visible_stages": [],
                })
                video_db_id = add_video(url)
                self._add_history(
                    video_db_id,
                    "skipped_duplicate",
                    error_message="duplicado_url",
                    processing_time_seconds=0,
                )
                return "skipped"

        # 2. Setup
        cfg = self._get_current_config()
        output_dir = cfg["output_dir"]
        os.makedirs(output_dir, exist_ok=True)
        ffmpeg_path = cfg["ffmpeg_path"]
        cookies_path = cfg.get("cookies_path")
        text_source = cfg.get("text_source") or TEXT_SOURCE_WHISPER

        self.log(f"\n{'=' * 50}")
        self.log(f"📥 Processando: {url}")

        start_time = time.perf_counter()
        cancel_fn = lambda: self.cancel_requested

        # 2b. Caption resolution (QT-04C: L-01 / L-02)
        caption_for_save = None
        compare_caption = None
        if text_source != TEXT_SOURCE_WHISPER:  # also when resuming: the partial holds only media
            self.log(f"💬 Consultando legendas (modo={text_source})...")
            cap_res = resolve_caption_for_url(
                url,
                text_source=text_source,
                caption_language=cfg.get("caption_language"),
                whisper_language=cfg.get("whisper_language"),
                cookies_path=cookies_path,
                cancel_check=cancel_fn,
                logger=self.log,
            )
            if cap_res.cancelled or self.cancel_requested:
                return "cancelled"

            if cap_res.skip_no_caption:
                self.log(f"⏭️ Somente legenda: {cap_res.reason}")
                self._update_progress({
                    "stage": "pipeline_mode",
                    "mode": "caption",
                    "visible_stages": [],
                })
                cap_info = cap_res.video_info or {}
                source_site = Downloader.resolve_source_site(cap_info, url)
                video_db_id = add_video(
                    url,
                    video_id=cap_info.get("id"),
                    title=cap_info.get("title"),
                    channel=cap_info.get("uploader") or cap_info.get("channel"),
                    duration=cap_info.get("duration"),
                    thumbnail_url=cap_info.get("thumbnail"),
                    source_site=source_site,
                )
                self._add_history(
                    video_db_id,
                    "skipped_no_caption",
                    error_message=cap_res.reason,
                    processing_time_seconds=time.perf_counter() - start_time,
                )
                self._last_item_outcome = "skipped_no_caption"
                return "skipped"

            if cap_res.found and not cap_res.should_run_whisper:
                caption_for_save = cap_res.caption
                if not cfg["keep_audio"] and not cfg["keep_video"]:
                    # L-02: Caption suffices and media retention is off -> zero media downloaded!
                    return self._save_caption_only_result(
                        url,
                        caption_for_save,
                        existing_url=existing_url,
                        start_time=start_time,
                    )
                self.log(
                    "💬 Legenda válida obtida; baixando mídia apenas por retenção ativada (sem Whisper)."
                )
            elif cap_res.compare_mode:
                if cap_res.found:
                    compare_caption = cap_res.caption
                    self.log(
                        f"💬 Modo Comparar: legenda ({compare_caption.source_kind}, "
                        f"{compare_caption.source_language}) pronta; executando Whisper em seguida."
                    )
                else:
                    self.log(
                        f"⚠️ Modo Comparar: legenda indisponível ({cap_res.reason}). "
                        "Conservando apenas a transcrição do Whisper."
                    )
            elif not cap_res.found:
                self.log(f"ℹ️ Legenda não utilizada ({cap_res.reason}); seguindo com Whisper.")

        # Initialize modules
        downloader = Downloader(
            progress_callback=self._update_progress,
            logger=self.log,
            cancel_check=cancel_fn,
        )
        downloader.outputs = self._outputs
        downloader.max_height = cfg.get("video_max_height")
        downloader.confirm_above_limit = self._confirm_above_limit
        downloader.partial = self._partial
        downloader.pause_check = lambda: self.pause_requested
        audio_processor = AudioProcessor(
            ffmpeg_path=ffmpeg_path,
            logger=self.log,
            progress_callback=self._update_progress,
            cancel_check=cancel_fn,
        )
        
        self.progress("Iniciando download...")

        # 3. Download - Try streaming first if enabled, fallback to traditional
        arquivo_wav = None
        video_path = None
        info = None
        archive_audio = None  # high-quality audio archive (best quality + keep_audio)

        # HQ preserve path: best quality + keep_audio must use traditional download
        # so the original M4A/Opus is kept; streaming only produces WAV.
        preserve_hq_audio = bool(
            cfg.get("audio_download_best_quality", False) and cfg.get("keep_audio", False)
        )
        use_streaming = (
            cfg.get("use_streaming_pipeline", False)
            and not cfg["keep_video"]
            and not preserve_hq_audio
            and not resuming
        )
        if preserve_hq_audio and cfg.get("use_streaming_pipeline", False):
            self.log(
                "🎧 best_quality+keep_audio: pipeline tradicional para preservar áudio HQ"
            )

        self._streaming = use_streaming
        self._conversion_in_progress = True
        visible_stages = ["download", "conversion", "transcription"]
        # Notificar modo do pipeline
        if use_streaming:
            self._download_mode = "streaming"
            self._current_pipeline_mode = "streaming"
            self._update_progress({"stage": "pipeline_mode", "mode": "streaming", "visible_stages": visible_stages})
        elif cfg["keep_video"]:
            self._download_mode = "video"
            self._current_pipeline_mode = "video"
            self._update_progress({"stage": "pipeline_mode", "mode": "video", "visible_stages": visible_stages})
        elif preserve_hq_audio:
            self._download_mode = "audio"
            self._current_pipeline_mode = "traditional_hq"
            self._update_progress({"stage": "pipeline_mode", "mode": "traditional_hq", "visible_stages": visible_stages})
        else:
            self._download_mode = "audio"
            self._current_pipeline_mode = "traditional"
            self._update_progress({"stage": "pipeline_mode", "mode": "traditional", "visible_stages": visible_stages})

        self._update_progress({
            "stage": "download",
            "percent": 0,
            "indeterminate": bool(cfg["keep_video"]),
            "speed": "-",
            "eta": "-",
            "download_active": False,
        })

        if use_streaming:
            # STREAMING PIPELINE: Download + conversão simultâneos
            streaming_active = True

            def _streaming_progress(msg):
                if streaming_active:
                    self._update_progress(msg)

            try:
                self.log("🚀 Usando pipeline de streaming (download + conversão paralelos)")
                streaming_dl = StreamingDownloader(
                    progress_callback=_streaming_progress,
                    logger=self.log,
                    cancel_check=cancel_fn,
                )
                arquivo_wav, info = streaming_dl.download_and_convert_streaming(
                    url,
                    output_dir,
                    ffmpeg_path,
                    cookies_path,
                    best_quality=cfg.get("audio_download_best_quality", False),
                )

                if self.cancel_requested or getattr(streaming_dl, "cancelled", False):
                    self._streaming = False
                    self._publish_stats()
                    return "cancelled"

                if not arquivo_wav:
                    # Fallback para modo tradicional
                    self.log("⚠️ Streaming falhou, tentando modo tradicional...")
                    use_streaming = False

            except Exception as e:
                if self.cancel_requested:
                    self._streaming = False
                    self._publish_stats()
                    return "cancelled"
                self.log(f"⚠️ Erro no streaming pipeline: {e}, usando modo tradicional")
                use_streaming = False
            finally:
                streaming_active = False

            self._streaming = bool(use_streaming and arquivo_wav)
            self._publish_stats()
            if self._streaming:
                # The streaming producer atomically renames a fresh temporary WAV.
                self._outputs.retain(arquivo_wav, created=True)
            else:
                self._reset_item_stage_state()
                self._conversion_in_progress = True
                self._download_mode = "audio"
                self._current_pipeline_mode = "traditional"
                self._stage_reset_seq += 1
                self._update_progress({
                    "stage": "pipeline_mode",
                    "mode": "traditional",
                    "visible_stages": visible_stages,
                    "reset_token": self._stage_reset_seq,
                })
                self._update_progress({
                    "stage": "conversion",
                    "percent": 0,
                    "indeterminate": False,
                    "waiting": True,
                    "speed": "-",
                    "size_mb": 0,
                    "message": "Aguardando...",
                })

        # TRADITIONAL PIPELINE: Fallback ou quando keep_video=1
        extraction_attempted = False
        if not use_streaming or not arquivo_wav:
            if cfg["keep_video"]:
                self._download_mode = "video"
                self._download_in_progress = True
                self._download_max_percent = 0
                try:
                    video_path, info = downloader.download_video(
                        url,
                        output_dir,
                        ffmpeg_path,
                        cookies_path=cookies_path,
                        best_quality=cfg.get("video_download_best_quality", False),
                    )
                finally:
                    self._download_in_progress = False
                if self.cancel_requested or getattr(downloader, "cancelled", False):
                    self._publish_stats()
                    return "cancelled"
                if getattr(downloader, "paused", False):
                    return self._paused_download()
                self._pause_expired()
                if not video_path:
                    fail_stage = getattr(downloader, "last_failure_stage", None) or "download"
                    fail_info = info or getattr(downloader, "last_info", None)
                    if fail_stage == "conversion":
                        dl_mb = round(self._item_bytes / (1024 * 1024), 2)
                        self._update_progress({
                            "stage": "download",
                            "percent": 100,
                            "indeterminate": False,
                            "speed": "-",
                            "eta": "0s",
                            "downloaded_mb": dl_mb,
                            "total_mb": dl_mb,
                            "item_downloaded_bytes": self._item_bytes,
                            "download_active": False,
                        })
                        self._publish_stats()
                    return self._handle_failure(
                        url,
                        downloader.last_error or (
                            "Falha na conversão de vídeo" if fail_stage == "conversion" else "Falha no download"
                        ),
                        start_time,
                        info=fail_info,
                        keep_video=cfg["keep_video"],
                        failed_stage=fail_stage,
                    )

                dl_mb = round(self._item_bytes / (1024 * 1024), 2)
                self._update_progress({
                    "stage": "download",
                    "percent": 100,
                    "indeterminate": False,
                    "speed": "-",
                    "eta": "0s",
                    "downloaded_mb": dl_mb,
                    "total_mb": dl_mb,
                    "item_downloaded_bytes": self._item_bytes,
                    "download_active": False,
                })
                self._publish_stats()
                self._outputs.retain(video_path)
                self._outputs.watch(Path(output_dir) / f"{Path(video_path).stem}.wav")
                if caption_for_save is None or cfg["keep_audio"]:
                    extraction_attempted = True
                    arquivo_wav = audio_processor.extract_audio(video_path, output_dir)
                    if self.cancel_requested:
                        return "cancelled"
                    if not arquivo_wav and caption_for_save is not None:
                        self.log("⚠️ Áudio não guardado: não foi possível extraí-lo do vídeo. A legenda será salva.")
            else:
                self._download_mode = "audio"
                self._download_in_progress = True
                self._download_max_percent = 0
                try:
                    arquivo_wav, info = downloader.download_audio(
                        url,
                        output_dir,
                        ffmpeg_path,
                        cookies_path=cookies_path,
                        best_quality=cfg.get("audio_download_best_quality", False),
                        keep_archive=cfg.get("keep_audio", False),
                    )
                finally:
                    self._download_in_progress = False
                if self.cancel_requested or getattr(downloader, "cancelled", False):
                    self._publish_stats()
                    return "cancelled"
                if getattr(downloader, "paused", False):
                    return self._paused_download()
                self._pause_expired()
                archive_audio = downloader.last_archive_audio_path
                dl_fail_stage = getattr(downloader, "last_failure_stage", None)
                if arquivo_wav or dl_fail_stage == "conversion":
                    dl_mb = round(self._item_bytes / (1024 * 1024), 2)
                    self._update_progress({
                        "stage": "download",
                        "percent": 100,
                        "indeterminate": False,
                        "speed": "-",
                        "eta": "0s",
                        "downloaded_mb": dl_mb,
                        "total_mb": dl_mb,
                        "item_downloaded_bytes": self._item_bytes,
                        "download_active": False,
                    })
                self._publish_stats()

            if arquivo_wav and not cfg["keep_video"]:
                # Normalize if we just downloaded audio (already extracted by yt-dlp usually, but ensuring 16k mono)
                # Actually downloader ensures wav 16k, but normalizer double checks encoding
                arquivo_wav = audio_processor.normalize_audio(arquivo_wav, output_dir)
                if self.cancel_requested:
                    return "cancelled"

            self._outputs.retain(arquivo_wav, archive_audio)

        if self.cancel_requested:
            return "cancelled"
        if not arquivo_wav and not (caption_for_save is not None and video_path):
            dl_fail_stage = getattr(downloader, "last_failure_stage", None)
            if extraction_attempted or dl_fail_stage == "conversion":
                fail_stage = "conversion"
                fail_error = (
                    (audio_processor.last_error if extraction_attempted else None)
                    or downloader.last_error
                    or "Falha na conversão de áudio"
                )
            else:
                fail_stage = "download"
                fail_error = downloader.last_error or "Falha no download/extracao"
            return self._handle_failure(
                url,
                fail_error,
                start_time,
                info or getattr(downloader, "last_info", None),
                video_path,
                cfg["keep_video"],
                failed_stage=fail_stage,
            )

        # Atualizar NERD Panel com informações do sistema de arquivos
        if info:
            self.progress({
                "stage": "nerd_download",
                "format": info.get("format", "N/A"),
                "codec": info.get("acodec", "N/A"),
                "url": url[:80],
            })
            
            self.progress({
                "stage": "nerd_filesystem",
                "output_dir": output_dir,
                "video_id": info.get("id", "N/A"),
            })

        self.log(f"✅ Download: {info.get('title') if info else 'audio'}")
        
        # 4. Save Video Info
        source_site = Downloader.resolve_source_site(info, url)
        video_db_id = add_video(
            url,
            video_id=(info or {}).get("id"),
            title=(info or {}).get("title"),
            channel=(info or {}).get("uploader") or (info or {}).get("channel"),
            duration=(info or {}).get("duration"),
            thumbnail_url=(info or {}).get("thumbnail"),
            audio_path=arquivo_wav if cfg["keep_audio"] else None,
            video_path=video_path if cfg["keep_video"] else None,
            source_site=source_site,
        )
        
        if not cfg["keep_audio"]:
            update_video_media(video_db_id, audio_path=None, video_path=video_path if cfg["keep_video"] else None)

        # 5. Check duplicate video ID if URL was new (scoped by source_site)
        if not existing_url:
            existing_video = get_latest_transcription_for_source(
                video_id=(info or {}).get("id"),
                source_site=source_site,
            )
            if existing_video:
                if not self._confirm_duplicate(
                    "Transcricao existente",
                    "Ja existe transcricao para este video. Reprocessar?",
                    kind="duplicate_video",
                    data={"video_id": (info or {}).get("id"), "url": url},
                ):
                    if self.cancel_requested:
                        self._cleanup(
                            arquivo_wav,
                            cfg["keep_audio"],
                            extra_paths=[archive_audio] if archive_audio else None,
                        )
                        return "cancelled"
                    self.log("⏭️ Transcricao existente para video. Ignorado.")
                    self._finalize_conversion(arquivo_wav)
                    self._update_progress({
                        "stage": "pipeline_mode",
                        "mode": self._current_pipeline_mode or "traditional",
                        "visible_stages": ["download", "conversion"],
                    })
                    self._cleanup(
                        arquivo_wav,
                        cfg["keep_audio"],
                        extra_paths=[archive_audio] if archive_audio else None,
                    )
                    self._add_history(
                        video_db_id,
                        "skipped_duplicate",
                        error_message="duplicado_video",
                        audio_path=arquivo_wav if cfg["keep_audio"] else None,
                        video_path=video_path if cfg["keep_video"] else None,
                        processing_time_seconds=time.perf_counter() - start_time,
                    )
                    return "skipped"

        # 6. If caption suffices (media downloaded solely for retention), skip Whisper!
        if caption_for_save is not None:
            self._finalize_conversion(arquivo_wav)
            tid = save_transcription(
                video_db_id,
                caption_for_save.text,
                segments=caption_for_save.segments,
                language=caption_for_save.source_language,
                model=caption_for_save.source_kind,
                source_kind=caption_for_save.source_kind,
                source_language=caption_for_save.source_language,
                is_effective=1,
                **self._owner_kwargs(),
            )
            if tid is not None:
                self.produced_results.append(
                    {
                        "transcription_id": int(tid),
                        "video_id": int(video_db_id) if video_db_id is not None else None,
                    }
                )
            self._add_history(
                video_db_id,
                "sucesso",
                audio_path=arquivo_wav if cfg["keep_audio"] else None,
                video_path=video_path if cfg["keep_video"] else None,
                processing_time_seconds=time.perf_counter() - start_time,
            )
            self._cleanup(
                arquivo_wav,
                cfg["keep_audio"],
                extra_paths=[archive_audio] if archive_audio else None,
            )
            self._last_item_outcome = "caption"
            self.progress("Concluido")
            return "success"

        # 6. ASR preprocess (once) then hash of effective WAV
        prep = self._apply_asr_preprocess(arquivo_wav, cfg, audio_processor)
        self._finalize_conversion(arquivo_wav, prep)
        audio_hash = prep.audio_hash
        existing_hash = get_transcription_by_audio_hash(audio_hash)
        if existing_hash:
            if not self._confirm_duplicate(
                "Audio ja transcrito",
                "Este audio ja foi transcrito. Reprocessar mesmo assim?",
                kind="duplicate_audio",
                data={"audio_hash": audio_hash, "url": url},
            ):
                if self.cancel_requested:
                    self._cleanup(
                        arquivo_wav,
                        cfg["keep_audio"],
                        extra_paths=[archive_audio] if archive_audio else None,
                    )
                    return "cancelled"
                self.log("⏭️ Audio duplicado. Ignorado.")
                self._update_progress({
                    "stage": "pipeline_mode",
                    "mode": self._current_pipeline_mode or "traditional",
                    "visible_stages": ["download", "conversion"],
                })
                self._cleanup(
                    arquivo_wav,
                    cfg["keep_audio"],
                    extra_paths=[archive_audio] if archive_audio else None,
                )
                self._add_history(
                    video_db_id,
                    "skipped_duplicate",
                    error_message="duplicado_audio",
                    audio_path=arquivo_wav if cfg["keep_audio"] else None,
                    video_path=video_path if cfg["keep_video"] else None,
                    processing_time_seconds=time.perf_counter() - start_time,
                )
                return "skipped"

        # 7. Transcribe
        return self._run_transcription(
            arquivo_wav, output_dir, video_db_id, audio_hash, start_time, cfg,
            video_path=video_path if cfg["keep_video"] else None,
            archive_audio=archive_audio,
            preprocess_result=prep,
            compare_caption=compare_caption,
        )

    def _save_caption_only_result(self, url, caption, *, existing_url, start_time):
        """Persist a validated caption without downloading any audio/video (L-02)."""
        info = caption.video_info or {}
        source_site = Downloader.resolve_source_site(info, url)
        if not existing_url and info.get("id"):
            existing_video = get_latest_transcription_for_source(
                video_id=info.get("id"),
                source_site=source_site,
            )
            if existing_video:
                if not self._confirm_duplicate(
                    "Transcricao existente",
                    "Ja existe transcricao para este video. Reprocessar?",
                    kind="duplicate_video",
                    data={"video_id": info.get("id"), "url": url},
                ):
                    if self.cancel_requested:
                        return "cancelled"
                    self.log("⏭️ Transcricao existente para video. Ignorado.")
                    video_db_id = add_video(
                        url,
                        video_id=info.get("id"),
                        title=info.get("title"),
                        channel=info.get("uploader") or info.get("channel"),
                        duration=info.get("duration"),
                        thumbnail_url=info.get("thumbnail"),
                        source_site=source_site,
                    )
                    self._add_history(
                        video_db_id,
                        "skipped_duplicate",
                        error_message="duplicado_video",
                        processing_time_seconds=time.perf_counter() - start_time,
                    )
                    return "skipped"

        self._update_progress({
            "stage": "pipeline_mode",
            "mode": "caption",
            "visible_stages": [],
        })
        video_db_id = add_video(
            url,
            video_id=info.get("id"),
            title=info.get("title"),
            channel=info.get("uploader") or info.get("channel"),
            duration=info.get("duration"),
            thumbnail_url=info.get("thumbnail"),
            source_site=source_site,
        )
        tid = save_transcription(
            video_db_id,
            caption.text,
            segments=caption.segments,
            language=caption.source_language,
            model=caption.source_kind,
            source_kind=caption.source_kind,
            source_language=caption.source_language,
            is_effective=1,
            **self._owner_kwargs(),
        )
        if tid is not None:
            self.produced_results.append(
                {
                    "transcription_id": int(tid),
                    "video_id": int(video_db_id) if video_db_id is not None else None,
                }
            )
        self._add_history(
            video_db_id,
            "sucesso",
            processing_time_seconds=time.perf_counter() - start_time,
        )
        self._last_item_outcome = "caption"
        self.log(
            f"✅ Legenda salva ({caption.source_kind}, {caption.source_language}) sem baixar mídia."
        )
        self.progress("Concluido")
        return "success"

    def processar_arquivo_local(self, file_path):
        # 1. Setup
        cfg = self._get_current_config()
        output_dir = cfg["output_dir"]
        os.makedirs(output_dir, exist_ok=True)
        ffmpeg_path = cfg["ffmpeg_path"]
        
        file_path = str(file_path)
        if not os.path.exists(file_path):
            self.log(f"❌ Arquivo local nao encontrado: {file_path}")
            self._update_progress({"stage": "pipeline_mode", "mode": "local", "visible_stages": []})
            video_db_id = add_video(file_path, title=Path(file_path).stem, source_site="local")
            self._add_history(video_db_id, "erro_transcricao", error_message="Arquivo nao encontrado", processing_time_seconds=0)
            return "failed"

        text_source = cfg.get("text_source") or TEXT_SOURCE_WHISPER
        if text_source == TEXT_SOURCE_CAPTION_ONLY:
            reason = "Arquivos locais não possuem legenda remota para o modo 'Somente legenda'."
            self.log(f"⏭️ {reason}")
            self._update_progress({"stage": "pipeline_mode", "mode": "local", "visible_stages": []})
            video_db_id = add_video(file_path, title=Path(file_path).stem, source_site="local")
            self._add_history(video_db_id, "skipped_no_caption", error_message=reason, processing_time_seconds=0)
            self._last_item_outcome = "skipped_no_caption"
            return "skipped"
        if text_source != TEXT_SOURCE_WHISPER:
            self.log(
                f"ℹ️ Arquivo local não possui legenda remota (modo={text_source}); seguindo com Whisper."
            )

        existing_url = get_latest_transcription_for_source(url=file_path)
        if existing_url:
            if not self._confirm_duplicate(
                "Transcricao existente",
                "Ja existe transcricao. Reprocessar?",
                kind="duplicate_url",
                data={"url": file_path},
            ):
                if self.cancel_requested:
                    return "cancelled"
                self.log("⏭️ Ignorado.")
                self._update_progress({"stage": "pipeline_mode", "mode": "local", "visible_stages": []})
                video_db_id = add_video(file_path, title=Path(file_path).stem, source_site="local")
                self._add_history(video_db_id, "skipped_duplicate", error_message="duplicado_local", processing_time_seconds=0)
                return "skipped"

        self.log(f"\n{'=' * 50}")
        self.log(f"📥 Processando arquivo local: {file_path}")

        start_time = time.perf_counter()

        self._download_mode = "local"
        self._current_pipeline_mode = "local"
        self._download_in_progress = False
        self._conversion_in_progress = True
        self._update_progress({
            "stage": "pipeline_mode",
            "mode": "local",
            "visible_stages": ["conversion", "transcription"],
        })

        # Init modules
        audio_processor = AudioProcessor(
            ffmpeg_path=ffmpeg_path,
            logger=self.log,
            progress_callback=self._update_progress,
            cancel_check=lambda: self.cancel_requested,
        )
        
        # 2. Convert/Extract
        ext = Path(file_path).suffix.lower()
        is_video = ext in {".mp4", ".mkv", ".mov", ".webm", ".avi"}
        
        video_path = file_path if (is_video and cfg["keep_video"]) else None
        base_name = f"{Path(file_path).stem}_{int(start_time)}"
        
        self._outputs.watch(Path(output_dir) / f"{base_name}.wav")
        audio_path = None
        if is_video:
            audio_path = audio_processor.convert_to_wav(file_path, output_dir, base_name, "Extraindo audio...")
        else:
            audio_path = audio_processor.convert_to_wav(file_path, output_dir, base_name, "Convertendo audio...")

        if self.cancel_requested:
            return "cancelled"
        if audio_path and Path(audio_path) != Path(file_path):
            self._outputs.retain(audio_path)
        if not audio_path:
            self._conversion_in_progress = False
            self._update_progress({
                "stage": "conversion",
                "percent": self._conversion_max_percent,
                "indeterminate": False,
                "failed": True,
                "format": self._conversion_last_format,
                "speed": "-",
                "size_mb": self._conversion_last_size_mb,
                "message": "Falhou",
            })
            self._update_progress({
                "stage": "pipeline_mode",
                "mode": "local",
                "visible_stages": ["conversion"],
            })
            video_db_id = add_video(file_path, title=Path(file_path).stem, source_site="local")
            self._add_history(video_db_id, "erro_transcricao", error_message="Falha conversao audio", processing_time_seconds=time.perf_counter() - start_time)
            return "failed"

        # 3. Save DB Info
        video_db_id = add_video(
            file_path,
            title=Path(file_path).stem,
            audio_path=audio_path if cfg["keep_audio"] else None,
            video_path=video_path,
            source_site="local",
        )
        if not cfg["keep_audio"]:
            update_video_media(video_db_id, audio_path=None, video_path=video_path)

        # 4. ASR preprocess (once) then hash of effective WAV
        prep = self._apply_asr_preprocess(audio_path, cfg, audio_processor)
        self._finalize_conversion(audio_path, prep)
        audio_hash = prep.audio_hash
        existing_hash = get_transcription_by_audio_hash(audio_hash)
        if existing_hash:
             if not self._confirm_duplicate(
                 "Audio ja transcrito",
                 "Reprocessar?",
                 kind="duplicate_audio",
                 data={"audio_hash": audio_hash, "url": file_path},
             ):
                 if self.cancel_requested:
                     self._cleanup(audio_path, cfg["keep_audio"])
                     return "cancelled"
                 self.log("⏭️ Duplicado.")
                 self._update_progress({
                     "stage": "pipeline_mode",
                     "mode": "local",
                     "visible_stages": ["conversion"],
                 })
                 self._cleanup(audio_path, cfg["keep_audio"])
                 self._add_history(video_db_id, "skipped_duplicate", error_message="duplicado_audio", audio_path=audio_path if cfg["keep_audio"] else None, video_path=video_path, processing_time_seconds=time.perf_counter()-start_time)
                 return "skipped"

        # 5. Transcribe
        return self._run_transcription(
            audio_path, output_dir, video_db_id, audio_hash, start_time, cfg,
            video_path=video_path,
            preprocess_result=prep,
        )

    def _apply_asr_preprocess(self, audio_path, cfg, audio_processor=None):
        """Apply ASR preprocess once before post-process hash / Whisper."""
        preset = cfg.get("asr_audio_preprocess") or "off"
        proc = audio_processor or AudioProcessor(
            ffmpeg_path=cfg.get("ffmpeg_path") or "ffmpeg",
            logger=self.log,
            progress_callback=self._update_progress,
        )
        self.progress(
            {
                "stage": "audio_preprocess",
                "message": f"Pré-processamento ASR ({preset})...",
                "requested_preset": preset,
            }
        )
        result = proc.preprocess_for_asr(
            audio_path,
            preset,
            cancel_check=lambda: self.cancel_requested,
        )
        self._last_preprocess = result
        if result.fallback_reason:
            self.log(
                f"⚠️ ASR preprocess fallback: requested={result.requested_preset} "
                f"applied={result.applied_preset} reason={result.fallback_reason}"
            )
        elif result.applied_preset != "off":
            self.log(f"🎧 ASR preprocess aplicado: {result.applied_preset}")
        return result

    def _run_transcription(
        self,
        audio_path,
        output_dir,
        video_db_id,
        audio_hash,
        start_time,
        cfg,
        video_path=None,
        archive_audio=None,
        preprocess_result=None,
        compare_caption=None,
    ):
        audio_processor = AudioProcessor(logger=self.log)
        duration = audio_processor.get_wav_duration(audio_path)
        
        # Enviar dados NERD de conversão
        self.progress({
            "stage": "nerd_conversion",
            "ffmpeg_command": "-ar 16000 -ac 1 -c:a pcm_s16le",
            "sample_rate": "48000 Hz → 16000 Hz",
            "channels": "stereo → mono",
            "output_bitrate": "256 kbps (16-bit PCM)"
        })
        
        whisper_options = dict(
            cli_path=cfg["whisper_cli"],
            model_path=cfg["whisper_model"],
            language=cfg["whisper_language"],
            threads=cfg["whisper_threads"],
            beam_size=cfg["whisper_beam_size"],
            best_of=cfg["whisper_best_of"],
            logger=self.log,
            progress_callback=self._update_progress,
            cancel_check_callback=lambda: self.cancel_requested,
            long_audio_threshold_seconds=cfg.get(
                "whisper_long_audio_threshold_seconds", 600
            ),
            chunk_seconds=cfg.get("whisper_chunk_seconds", 300),
            chunk_overlap_seconds=cfg.get("whisper_chunk_overlap_seconds", 5),
            prefer_silence_chunks=cfg.get("whisper_prefer_silence_chunks", True),
            silence_search_seconds=cfg.get(
                "whisper_chunk_silence_search_seconds", 15
            ),
            vad_enabled=cfg.get("whisper_vad_enabled", False),
            vad_model_path=cfg.get("whisper_vad_model", ""),
            max_context=cfg.get("whisper_max_context", -1),
            suppress_nst=cfg.get("whisper_suppress_nst", False),
            ffmpeg_path=cfg.get("ffmpeg_path") or "ffmpeg",
        )
        transcriber = Transcriber(
            use_gpu=cfg["whisper_use_gpu"],
            gpu_index=gpu_index(cfg.get("whisper_device")),
            require_gpu=bool(cfg.get("whisper_device_required", False)),
            **whisper_options,
        )
        
        # Enviar dados NERD de transcrição
        model_name = os.path.basename(cfg["whisper_model"]) if cfg["whisper_model"] else "default"
        self.progress({
            "stage": "nerd_transcription",
            "model": model_name,
            "backend": "whisper.cpp",
            "language_prob": f"{cfg['whisper_language']}",
            "speed": "calculando..."
        })

        audio = Path(audio_path)
        for base in (audio, Path(output_dir) / audio.name):
            for suffix in (".txt", ".srt"):
                self._outputs.watch(str(base) + suffix, base.with_suffix(suffix))

        # Validate frozen Whisper model metadata when contract_version >= 2
        model_err = self._validate_frozen_model(cfg)
        if model_err:
            self.last_error = model_err
            self.log(f"❌ {model_err}")
            elapsed = time.perf_counter() - start_time
            if not self.cancel_requested:
                self._update_progress({
                    "stage": "transcription",
                    "percent": self._transcription_max_percent,
                    "indeterminate": False,
                    "failed": True,
                    "elapsed": "00:00",
                    "model": cfg.get("whisper_model") or "",
                    "message": "Falhou",
                })
                self._add_history(
                    video_db_id,
                    "erro_transcricao",
                    error_message=model_err,
                    audio_path=audio_path if cfg["keep_audio"] else None,
                    video_path=video_path,
                    processing_time_seconds=elapsed,
                )
            self._cleanup(audio_path, cfg["keep_audio"], extra_paths=[archive_audio] if archive_audio else None)
            return "cancelled" if self.cancel_requested else "failed"

        transcribe_start = time.perf_counter()
        arquivo_txt = transcriber.transcribe(audio_path, output_dir, duration=duration)
        gpu_problem = getattr(transcriber, "gpu_problem", None)

        # Device fallback policy (contract section 4 & 7):
        # device='auto' or 'gpu:N' retries ONCE on CPU without asking when not device_required.
        # When device_required=True, ask 'cpu_fallback' via app.interactions.
        if not arquivo_txt and not self.cancel_requested:
            from app.job_options import is_gpu_failure_error

            device = cfg.get("whisper_device", "auto" if cfg.get("whisper_use_gpu") else "cpu")
            device_required = bool(cfg.get("whisper_device_required", False))
            if device != "cpu" and cfg.get("whisper_use_gpu") and is_gpu_failure_error(transcriber.last_error):
                allow_cpu = True
                gpu_problem = gpu_failure_reason(transcriber.last_error)
                if device_required:
                    outcome = request_interaction(
                        "cpu_fallback",
                        job_id=self.job_id,
                        title="Falha de GPU",
                        message=(
                            f"Falha de GPU ({gpu_problem}). "
                            "Deseja continuar a transcrição em CPU?"
                        ),
                        data={"error": str(transcriber.last_error or "")},
                        timeout_seconds=self.interaction_timeout,
                        cancel_check=lambda: self.cancel_requested,
                        logger=self.log,
                    )
                    allow_cpu = outcome.accepted
                    if not allow_cpu:
                        err_msg = (
                            f"Falha de GPU ({gpu_problem}) com device_required ativo; "
                            "autorize o reprocessamento em CPU para continuar."
                        )
                        transcriber.last_error = err_msg
                        self.last_error = err_msg
                        self.log(f"❌ {err_msg}")
                if allow_cpu and not self.cancel_requested:
                    self.log(
                        f"⚠️ Falha de GPU detectada ({gpu_problem}). "
                        "Tentando novamente em CPU (1 tentativa)..."
                    )
                    cpu_transcriber = Transcriber(use_gpu=False, **whisper_options)
                    arquivo_txt = cpu_transcriber.transcribe(audio_path, output_dir, duration=duration)
                    transcriber = cpu_transcriber

        transcribe_elapsed = time.perf_counter() - transcribe_start
        elapsed = time.perf_counter() - start_time
        
        # Atualizar NERD com velocidade real da transcrição (sem incluir download)
        if duration and duration > 0:
            speed = duration / transcribe_elapsed if transcribe_elapsed > 0 else 0
            self.progress({
                "stage": "nerd_transcription",
                "model": model_name,
                "backend": f"whisper.cpp · {getattr(transcriber, 'backend', 'Indeterminado')}"
                + (f" · sem GPU: {gpu_problem}" if gpu_problem else ""),
                "gpu_problem": gpu_problem,
                "language_prob": f"{cfg['whisper_language']}",
                "speed": f"{speed:.2f}x realtime",
                "processing_time": f"{transcribe_elapsed:.1f}s"
            })

        if arquivo_txt:
            self._outputs.retain(arquivo_txt, Path(arquivo_txt).with_suffix(".srt"))
            self.log(f"✅ Transcricao salva: {arquivo_txt}")
            text = ""

            try:
                with open(arquivo_txt, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except Exception as e:
                self.log(f"❌ Erro leitura: {e}")

            prep = preprocess_result or self._last_preprocess
            comparison_group = str(uuid.uuid4()) if compare_caption is not None else None
            tid = save_transcription(
                video_db_id,
                text,
                segments=transcriber.last_segments,
                language=cfg["whisper_language"],
                model=cfg["whisper_model"],
                audio_hash=audio_hash,
                source_audio_hash=getattr(prep, "source_audio_hash", None),
                asr_preprocess_requested=getattr(prep, "requested_preset", None),
                asr_preprocess_applied=getattr(prep, "applied_preset", None),
                asr_preprocess_filter=getattr(prep, "filter_graph", None),
                asr_preprocess_fallback_reason=getattr(prep, "fallback_reason", None),
                source_kind="whisper",
                comparison_group=comparison_group,
                is_effective=1,
                **self._owner_kwargs(),
            )
            if tid is not None:
                self.produced_results.append(
                    {
                        "transcription_id": int(tid),
                        "video_id": int(video_db_id) if video_db_id is not None else None,
                    }
                )
            if compare_caption is not None and comparison_group is not None:
                cap_tid = save_transcription(
                    video_db_id,
                    compare_caption.text,
                    segments=compare_caption.segments,
                    language=compare_caption.source_language,
                    model=compare_caption.source_kind,
                    source_kind=compare_caption.source_kind,
                    source_language=compare_caption.source_language,
                    comparison_group=comparison_group,
                    is_effective=0,
                    **self._owner_kwargs(),
                )
                if cap_tid is not None:
                    self.log(
                        f"💬 Legenda ({compare_caption.source_kind}, {compare_caption.source_language}) "
                        f"guardada no grupo de comparação {comparison_group[:8]} (alternativa à transcrição Whisper)."
                    )
            self._add_history(
                video_db_id, "sucesso", output_file=arquivo_txt,
                audio_path=audio_path if cfg["keep_audio"] else None,
                video_path=video_path,
                processing_time_seconds=elapsed
            )
        else:
            if not self.cancel_requested:
                self.log("❌ Falha na transcricao")
                self.last_error = transcriber.last_error or self.last_error or "Erro desconhecido"
                minutes = int(transcribe_elapsed // 60)
                secs = int(transcribe_elapsed % 60)
                self._update_progress({
                    "stage": "transcription",
                    "percent": self._transcription_max_percent,
                    "indeterminate": False,
                    "failed": True,
                    "elapsed": f"{minutes:02d}:{secs:02d}",
                    "model": cfg.get("whisper_model") or "",
                    "message": "Falhou",
                })
                self._add_history(
                    video_db_id, "erro_transcricao", error_message=transcriber.last_error or "Erro desconhecido",
                    audio_path=audio_path if cfg["keep_audio"] else None,
                    video_path=video_path,
                    processing_time_seconds=elapsed
                )
            else:
                self.log("⚠️ Transcrição cancelada.")

        self._cleanup(audio_path, cfg["keep_audio"], extra_paths=[archive_audio] if archive_audio else None)
        if self.cancel_requested and not arquivo_txt:
            return "cancelled"
        self.progress("Concluido")
        return "success" if arquivo_txt else "failed"

    def _cleanup(self, audio_path, keep_audio, extra_paths=None):
        if keep_audio:
            return
        from config import assert_write_allowed

        paths = []
        if audio_path:
            paths.append(audio_path)
        for extra in extra_paths or []:
            if extra:
                paths.append(extra)
        for path in paths:
            try:
                if path and os.path.exists(path):
                    assert_write_allowed(path, operation="cleanup_remove")
                    os.remove(path)
                    self.log(f"🗑️ Audio removido: {os.path.basename(path)}")
            except Exception:
                pass

    def _handle_failure(
        self,
        url,
        error,
        start_time,
        info=None,
        video_path=None,
        keep_video=False,
        failed_stage="download",
    ):
        self._download_in_progress = False
        self._conversion_in_progress = False
        if failed_stage == "conversion":
            self._update_progress({
                "stage": "conversion",
                "percent": self._conversion_max_percent,
                "indeterminate": False,
                "failed": True,
                "format": self._conversion_last_format,
                "speed": "-",
                "size_mb": self._conversion_last_size_mb,
                "message": "Falhou",
            })
            self._update_progress({
                "stage": "pipeline_mode",
                "mode": self._current_pipeline_mode or "video",
                "visible_stages": ["download", "conversion"],
            })
        else:
            self._update_progress({
                "stage": "download",
                "percent": self._download_max_percent,
                "indeterminate": False,
                "failed": True,
                "speed": "-",
                "eta": "-",
                "download_active": False,
                "message": "Falhou",
            })
            self._update_progress({
                "stage": "pipeline_mode",
                "mode": self._current_pipeline_mode or "traditional",
                "visible_stages": ["download"],
            })
        video_db_id = add_video(
            url,
            video_id=(info or {}).get("id"),
            title=(info or {}).get("title"),
            video_path=video_path if keep_video else None,
            source_site=Downloader.resolve_source_site(info, url),
        )
        history_status = "erro_conversao" if failed_stage == "conversion" else "erro_download"
        self._add_history(
            video_db_id,
            history_status,
            error_message=error,
            processing_time_seconds=time.perf_counter() - start_time,
        )
        self.log("❌ Falha na conversão" if failed_stage == "conversion" else "❌ Falha no download")
        return "failed"

    def _validate_frozen_model(self, cfg) -> str:
        """Verify frozen v2 Whisper model still exists and matches saved size & mtime."""
        if int(getattr(self, "contract_version", 1) or 1) < 2:
            return ""
        opts = self.job_options if isinstance(self.job_options, dict) else {}
        if "model_path" not in opts:
            return ""
        model_path = str(cfg.get("whisper_model") or "").strip()
        saved_size = cfg.get("whisper_model_size")
        saved_mtime = cfg.get("whisper_model_mtime")
        if saved_size is None and saved_mtime is None:
            # Model was not present at enqueue time (e.g. unit test mock); only validate if a path was explicitly frozen and missing when metadata existed
            return ""
        p = Path(model_path).expanduser() if model_path else None
        if p is None or not p.is_file():
            return (
                f"Modelo Whisper ausente: '{os.path.basename(model_path) if model_path else ''}'. "
                "Reprocesse o trabalho com o modelo atual."
            )
        try:
            st = p.stat()
        except OSError as exc:
            return (
                f"Não foi possível verificar o modelo Whisper ({exc}). "
                "Reprocesse o trabalho com o modelo atual."
            )
        if saved_size is not None and int(st.st_size) != int(saved_size):
            return (
                f"Modelo Whisper alterado (tamanho diferente do congelado ao enfileirar). "
                "Reprocesse o trabalho com o modelo atual."
            )
        if saved_mtime is not None and abs(float(st.st_mtime) - float(saved_mtime)) > 1e-3:
            return (
                f"Modelo Whisper alterado (data de modificação diferente da congelada ao enfileirar). "
                "Reprocesse o trabalho com o modelo atual."
            )
        return ""

    def _get_current_config(self):
        from config import resolve_safe_output_dir, stage_cookies_for_isolated_mode

        use_frozen = (
            int(getattr(self, "contract_version", 1) or 1) >= 2
            and isinstance(self.job_options, dict)
            and len(self.job_options) > 0
        )
        opts = self.job_options if use_frozen else {}

        raw_output_dir = opts["output_dir"] if ("output_dir" in opts and opts["output_dir"]) else get_setting("output_dir")
        output_dir = resolve_safe_output_dir(raw_output_dir, logger=self.log)

        # Cookies: frozen v2 job uses ONLY its chosen reference (no fallback if chosen file disappeared).
        cookies_path = None
        if use_frozen and "cookie_source" in opts:
            cs = str(opts.get("cookie_source") or "none").lower()
            if cs == "browser":
                cookies_path = BROWSER_PREFIX + str(opts.get("browser_name") or "")
            elif cs == "file":
                cpath = opts.get("cookie_path")
                if cpath:
                    cfile = Path(str(cpath))
                    if cfile.is_file():
                        cookies_path = cfile
                    else:
                        self.log(
                            "⚠️ Arquivo de cookies configurado ao enfileirar não foi encontrado; "
                            "nenhum outro arquivo será usado no lugar."
                        )
            # cs == "none" -> cookies_path remains None (no cwd cookies.txt fallback)
        else:
            cookies_path_setting = get_setting("cookies_path")
            if cookies_path_setting:
                cookies_file = Path(cookies_path_setting)
                if cookies_file.exists():
                    cookies_path = cookies_file
                else:
                    self.log("⚠️ Arquivo de cookies configurado não encontrado.")
            if not cookies_path:
                fallback_cookies = Path.cwd() / "cookies.txt"
                if fallback_cookies.exists():
                    cookies_path = fallback_cookies

        if isinstance(cookies_path, Path):
            cookies_path = stage_cookies_for_isolated_mode(cookies_path)

        chunk_threshold = (
            int(opts["long_audio_threshold_seconds"])
            if "long_audio_threshold_seconds" in opts
            else self._get_int_setting("whisper_long_audio_threshold_seconds", 600)
        )
        chunk_seconds = (
            int(opts["chunk_seconds"])
            if "chunk_seconds" in opts
            else self._get_int_setting("whisper_chunk_seconds", 300)
        )
        if not use_frozen and chunk_threshold == 3600 and chunk_seconds == 1800:
            chunk_threshold, chunk_seconds = 600, 300
            set_setting("whisper_long_audio_threshold_seconds", "600")
            set_setting("whisper_chunk_seconds", "300")
            set_setting("whisper_vad_enabled", "1")
            set_setting("whisper_max_context", "0")
            set_setting("whisper_suppress_nst", "1")
            self.log(
                "ℹ️ Chunking Whisper atualizado: threshold 10 min, pedaços 5 min, "
                "contexto zerado e tokens sem fala suprimidos."
            )

        whisper_model = opts["model_path"] if "model_path" in opts else (get_setting("whisper_model") or "")
        configured_vad = opts["vad_model"] if "vad_model" in opts else (get_setting("whisper_vad_model") or "")
        vad_model = self._resolve_vad_model(configured_vad, whisper_model=whisper_model)
        if not use_frozen and vad_model and not get_setting("whisper_vad_model"):
            set_setting("whisper_vad_model", vad_model)
            self.log(f"ℹ️ Modelo VAD detectado: {vad_model}")

        if "device" in opts:
            whisper_device = str(opts["device"]).lower()
            whisper_use_gpu = whisper_device != "cpu"
        else:
            whisper_use_gpu = get_setting("whisper_use_gpu") == "1"
            whisper_device = "auto" if whisper_use_gpu else "cpu"
        whisper_device_required = bool(opts.get("device_required", False)) if use_frozen else False

        return {
            # Machine-specific paths are NEVER frozen per job
            "ffmpeg_path": get_setting("ffmpeg_path"),
            "whisper_cli": get_setting("whisper_cli"),
            "whisper_model": whisper_model,
            "whisper_model_size": opts.get("model_size") if use_frozen else None,
            "whisper_model_mtime": opts.get("model_mtime") if use_frozen else None,
            "whisper_language": (opts["language"] if "language" in opts else (get_setting("whisper_language") or "pt")),
            "output_dir": output_dir,
            "keep_audio": bool(opts["keep_audio"]) if "keep_audio" in opts else (get_setting("keep_audio") == "1"),
            "keep_video": bool(opts["keep_video"]) if "keep_video" in opts else (get_setting("keep_video") == "1"),
            "video_download_best_quality": (
                bool(opts["video_best_quality"])
                if "video_best_quality" in opts
                else (get_setting("video_download_best_quality") == "1")
            ),
            "video_max_height": opts.get("video_max_height"),
            "audio_download_best_quality": (
                bool(opts["audio_best_quality"])
                if "audio_best_quality" in opts
                else (get_setting("audio_download_best_quality") == "1")
            ),
            "whisper_threads": (
                int(opts["threads"]) if "threads" in opts else self._get_int_setting("whisper_threads", 0)
            ),
            "whisper_beam_size": (
                int(opts["beam_size"]) if "beam_size" in opts else self._get_int_setting("whisper_beam_size", 1)
            ),
            "whisper_best_of": (
                int(opts["best_of"]) if "best_of" in opts else self._get_int_setting("whisper_best_of", 1)
            ),
            "whisper_use_gpu": whisper_use_gpu,
            "whisper_device": whisper_device,
            "whisper_device_required": whisper_device_required,
            "whisper_long_audio_threshold_seconds": chunk_threshold,
            "whisper_chunk_seconds": chunk_seconds,
            "whisper_chunk_overlap_seconds": (
                int(opts["chunk_overlap_seconds"])
                if "chunk_overlap_seconds" in opts
                else self._get_int_setting("whisper_chunk_overlap_seconds", 5)
            ),
            "whisper_chunk_silence_search_seconds": (
                int(opts["chunk_silence_search_seconds"])
                if "chunk_silence_search_seconds" in opts
                else self._get_int_setting("whisper_chunk_silence_search_seconds", 15)
            ),
            "whisper_prefer_silence_chunks": (
                bool(opts["prefer_silence_chunks"])
                if "prefer_silence_chunks" in opts
                else (get_setting("whisper_prefer_silence_chunks") != "0")
            ),
            "whisper_vad_enabled": (
                bool(opts["vad_enabled"])
                if "vad_enabled" in opts
                else (get_setting("whisper_vad_enabled") != "0")
            ),
            "whisper_vad_model": vad_model,
            "whisper_max_context": (
                int(opts["max_context"])
                if "max_context" in opts
                else self._get_int_setting("whisper_max_context", 0)
            ),
            "whisper_suppress_nst": (
                bool(opts["suppress_nst"])
                if "suppress_nst" in opts
                else (get_setting("whisper_suppress_nst") != "0")
            ),
            "use_streaming_pipeline": (
                bool(opts["streaming"])
                if "streaming" in opts
                else (get_setting("use_streaming_pipeline") == "1")
            ),
            "cookies_path": str(cookies_path) if cookies_path else None,
            "asr_audio_preprocess": self._resolve_asr_preprocess_preset(),
            "text_source": str(opts.get("text_source", TEXT_SOURCE_WHISPER)).lower() if use_frozen else (
                str((self.job_options or {}).get("text_source", TEXT_SOURCE_WHISPER)).lower()
                if isinstance(self.job_options, dict)
                else TEXT_SOURCE_WHISPER
            ),
            "caption_language": opts.get("caption_language") if use_frozen else (
                (self.job_options or {}).get("caption_language")
                if isinstance(self.job_options, dict)
                else None
            ),
            "on_duplicate": str(opts.get("on_duplicate", "ask")).lower() if use_frozen else (
                str((self.job_options or {}).get("on_duplicate", "ask")).lower()
                if isinstance(self.job_options, dict)
                else "ask"
            ),
        }

    def _resolve_asr_preprocess_preset(self):
        """Prefer job-frozen preset; else Settings; invalid → off (+ warning)."""
        if self.asr_audio_preprocess is not None:
            return normalize_asr_preprocess_preset(self.asr_audio_preprocess)
        raw = get_setting("asr_audio_preprocess")
        normalized = normalize_asr_preprocess_preset(raw)
        if raw is not None and str(raw).strip() and str(raw).strip().lower() != normalized:
            self.log(
                f"⚠️ asr_audio_preprocess legado/inválido '{raw}' → normalizado para '{normalized}'"
            )
        return normalized

    @staticmethod
    def _resolve_vad_model(configured, whisper_model=""):
        configured_path = Path(str(configured or "")).expanduser()
        if configured and configured_path.is_file():
            return str(configured_path.resolve())

        model_path = Path(str(whisper_model or "")).expanduser()
        search_dirs = []
        if whisper_model:
            search_dirs.append(model_path.parent)
        patterns = (
            "ggml-silero*.bin",
            "silero*-ggml.bin",
            "for-tests-silero*-ggml.bin",
        )
        for directory in search_dirs:
            if not directory.is_dir():
                continue
            for pattern in patterns:
                matches = sorted(directory.glob(pattern))
                if matches:
                    return str(matches[0].resolve())
        return ""

    def _get_int_setting(self, key, default):
        try:
            val = get_setting(key)
            return int(str(val).strip())
        except:
            return default

    def _confirm_duplicate(self, title, message, *, kind="duplicate_url", data=None):
        opts = self.job_options if isinstance(self.job_options, dict) else {}
        policy = str(opts.get("on_duplicate", "ask") or "ask").lower()
        if policy == "skip":
            return False
        if policy == "reprocess":
            return True
        if self.confirm is not None:
            return bool(self.confirm(title, message))
        outcome = request_interaction(
            kind,
            job_id=self.job_id,
            title=title,
            message=message,
            data=data,
            timeout_seconds=self.interaction_timeout,
            cancel_check=lambda: self.cancel_requested,
            logger=self.log,
        )
        return outcome.accepted

    def _confirm_above_limit(self, max_height):
        outcome = request_interaction(
            "quality_above_limit",
            job_id=self.job_id,
            title="Qualidade acima do limite",
            message=(
                f"Este vídeo não tem versão de até {max_height}p, ou o site não informa a resolução.\n\n"
                "Baixar a menor versão disponível?"
            ),
            data={"max_height": max_height},
            timeout_seconds=self.interaction_timeout,
            cancel_check=lambda: self.cancel_requested,
            logger=self.log,
        )
        return outcome.accepted

    def _paused_download(self):
        self._update_progress({
            "stage": "download",
            "percent": self._download_max_percent,
            "speed": "-",
            "eta": "-",
            "message": "Download pausado",
            "download_active": False,
            "pausable": False,
        })
        return "paused"

    def _pause_expired(self):
        if self.pause_requested:
            self.pause_requested = False
            self.log("ℹ️ O download terminou antes da pausa. O item segue até o fim.")

    def _reset_item_stage_state(self):
        self._download_mode = None
        self._current_pipeline_mode = None
        self._download_in_progress = False
        self._download_max_percent = 0
        self._conversion_in_progress = False
        self._conversion_max_percent = 0
        self._conversion_has_percent = False
        self._conversion_last_format = "PCM 16kHz Mono"
        self._conversion_last_size_mb = 0.0
        self._conversion_original_preserved_msg = None
        self._transcription_max_percent = 0

    def _reset_metrics(self):
        self._outputs = GeneratedFiles()
        self._item_index = 0
        self._item_bytes = self._batch_bytes = self._generated_bytes = 0
        self._streaming = self._unknown_bytes = self._transfer_active = False
        self._stage_reset_seq = 0
        self._reset_item_stage_state()

    def _finalize_conversion(self, audio_path, prep=None):
        """Publish the single final conversion completion event for the current item."""
        self._conversion_in_progress = False
        try:
            size_mb = round(os.path.getsize(audio_path) / (1024 * 1024), 2) if audio_path and os.path.exists(audio_path) else self._conversion_last_size_mb
        except OSError:
            size_mb = self._conversion_last_size_mb

        preserved_msg = self._conversion_original_preserved_msg
        if (
            not preserved_msg
            and prep is not None
            and getattr(prep, "requested_preset", "off") != "off"
            and getattr(prep, "applied_preset", "off") == "off"
            and getattr(prep, "fallback_reason", None)
        ):
            preserved_msg = "Pré-processamento falhou — áudio original mantido"

        self._update_progress({
            "stage": "conversion",
            "percent": 100,
            "indeterminate": False,
            "format": "Áudio original mantido" if preserved_msg else self._conversion_last_format,
            "speed": "-",
            "size_mb": size_mb,
            "message": preserved_msg or "Concluído",
            "_worker_final_conversion": True,
        })

    def _publish_stats(self, *, active=False, item_finished=False):
        # Polling can miss entire tracks or items. Publish absolute job totals.
        self._transfer_active = active
        unknown = self._unknown_bytes or self._streaming
        self.progress({
            "stage": "stats",
            "item_index": self._item_index,
            "item_finished": item_finished,
            "downloaded_bytes": None if unknown else self._batch_bytes + self._item_bytes,
            "generated_bytes": self._generated_bytes,
            "download_active": active,
        })

    def _update_progress(self, message):
        if not self.progress:
            return
        if isinstance(message, dict):
            message = dict(message, item_index=self._item_index)
            stage = message.get("stage")
            if stage == "download":
                self._item_bytes = message.get("item_downloaded_bytes", self._item_bytes)
                message["sample_at"] = time.monotonic()
                if self._download_in_progress and not message.get("failed"):
                    raw_pct = int(message.get("percent", 0) or 0)
                    if self._download_mode == "video":
                        message["indeterminate"] = True
                        message["track_percent"] = max(0, min(100, raw_pct))
                        message["percent"] = min(99, max(0, raw_pct))
                        self._download_max_percent = max(self._download_max_percent, message["percent"])
                    elif self._download_mode == "audio":
                        clamped = min(99, max(self._download_max_percent, raw_pct))
                        self._download_max_percent = clamped
                        message["indeterminate"] = False
                        message["percent"] = clamped
                elif not message.get("failed"):
                    raw_pct = int(message.get("percent", 0) or 0)
                    self._download_max_percent = max(self._download_max_percent, min(100, max(0, raw_pct)))
                active = message.get("download_active", message.get("speed") not in (None, "-"))
                self._publish_stats(active=active)
            elif stage == "conversion":
                is_final = bool(message.pop("_worker_final_conversion", False))
                if message.get("format"):
                    self._conversion_last_format = message["format"]
                if message.get("size_mb"):
                    self._conversion_last_size_mb = message["size_mb"]
                if message.get("preserved_original") and message.get("message"):
                    self._conversion_original_preserved_msg = message["message"]
                if (
                    self._conversion_in_progress
                    and not is_final
                    and not message.get("failed")
                    and not message.get("waiting")
                ):
                    if message.get("indeterminate"):
                        if self._conversion_has_percent:
                            message["percent"] = self._conversion_max_percent
                            message["indeterminate"] = False
                        else:
                            message["percent"] = 0
                            message["indeterminate"] = True
                    else:
                        raw_pct = int(message.get("percent", 0) or 0)
                        clamped = min(99, max(self._conversion_max_percent, raw_pct))
                        self._conversion_max_percent = clamped
                        self._conversion_has_percent = True
                        message["percent"] = clamped
                        message["indeterminate"] = False
                if self._transfer_active and not self._streaming:
                    self._publish_stats()
            elif stage == "transcription":
                if not message.get("failed") and not message.get("indeterminate"):
                    raw_pct = int(message.get("percent", 0) or 0)
                    self._transcription_max_percent = max(self._transcription_max_percent, min(100, max(0, raw_pct)))
                if self._transfer_active and not self._streaming:
                    self._publish_stats()
        self.progress(message)

    @staticmethod
    def _hash_file(path, chunk_size=1024 * 1024):
        hasher = hashlib.sha256()
        try:
            with open(path, "rb") as handle:
                while True:
                    chunk = handle.read(chunk_size)
                    if not chunk:
                        break
                    hasher.update(chunk)
            return hasher.hexdigest()
        except:
             return None

    def _parse_local_path(self, value, item_type=None):
        candidate = value
        if candidate.startswith("file://"):
            candidate = candidate[7:]
            if candidate.startswith("/") and len(candidate) > 2 and candidate[2] == ":":
                candidate = candidate[1:]

        candidate = urllib.parse.unquote(candidate.strip().strip("\""))
        candidate_path = Path(candidate).expanduser()
        if not candidate_path.is_absolute():
            candidate_path = Path.cwd() / candidate_path
        candidate_path = candidate_path.resolve()

        if item_type == "local":
            return str(candidate_path)

        if os.path.exists(candidate_path):
            return str(candidate_path)
        return None
