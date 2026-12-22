"""
Streaming Downloader - Download e conversão simultâneos usando pipes
Reduz tempo total permitindo overlap de download + conversão de áudio
"""

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional, Tuple, Dict, Any
import re

from core.download_process import (
    apply_cookies,
    DownloadSubprocessCancelled,
    DownloadSubprocessError,
    run_ytdlp_subprocess,
    sanitize_cookies_text,
    start_streaming_ytdlp_subprocess,
    ytdlp_version,
)
from utils.runtime_stats import register_child, stop_child, unregister_child


class StreamingDownloader:
    def __init__(self, progress_callback=None, logger=None, cancel_check=None):
        self.progress_callback = progress_callback
        self.logger = logger
        self.cancel_check = cancel_check or (lambda: False)
        self.cancelled = False
        self.last_error = None
        self._download_percent = 0
        self._conversion_percent = 0
        self._ytdlp_stderr_buffer = []  # Buffer para stderr do yt-dlp
        self._ffmpeg_stderr_buffer = []  # Buffer para stderr do FFmpeg

    def _log(self, message):
        if self.logger:
            self.logger(message)

    def _progress(self, data):
        if self.progress_callback:
            self.progress_callback(data)

    def download_and_convert_streaming(
        self, 
        url: str, 
        output_dir: str, 
        ffmpeg_path: str = "ffmpeg",
        cookies_path: Optional[str] = None,
        best_quality: bool = False,
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """
        Download e conversão simultâneos usando pipeline com pipes
        
        Args:
            url: URL do vídeo
            output_dir: Diretório de saída
            ffmpeg_path: Caminho para FFmpeg
            cookies_path: Caminho para arquivo de cookies (opcional)
            best_quality: usar formato de máxima qualidade de áudio
            
        Returns:
            Tuple (caminho_wav, info_dict) ou (None, None) em caso de erro
        """
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        self.cancelled = False
        self.last_error = None

        if self.cancel_check():
            self.cancelled = True
            self.last_error = "Processamento cancelado"
            return None, None

        # 1. Obter metadados primeiro (rápido, sem download)
        self._progress({"stage": "status", "message": "Obtendo informações do vídeo..."})
        
        # Log se cookies estão sendo usados (sem expor caminho/nome do arquivo)
        if apply_cookies({}, cookies_path):
            self._log("🍪 Cookies configurados para streaming")
        
        info = self._get_video_info(url, cookies_path)
        if self.cancel_check():
            self.cancelled = True
            self.last_error = "Processamento cancelado"
            return None, None
        if not info:
            self.last_error = "Falha ao obter informações do vídeo"
            return None, None

        video_id = info.get("id") or info.get("display_id") or "audio"
        temp_wav = output_dir / f"{video_id}.tmp.wav"
        output_wav = output_dir / f"{video_id}.wav"

        # Remover temporário antigo de execução anterior antes de iniciar o streaming
        self._cleanup_temp_files([temp_wav])

        # 2. Construir comandos / opções
        from core.downloader import Downloader

        fmt = Downloader.audio_format_spec(best_quality)
        stream_opts: Dict[str, Any] = {
            "format": fmt,
            "noplaylist": True,
            "extractor_retries": 3,
            "fragment_retries": 3,
            "http_headers": {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-us,en;q=0.5",
                "Sec-Fetch-Mode": "navigate",
            },
        }
        if best_quality:
            stream_opts["format_sort"] = ["abr", "asr"]
        apply_cookies(stream_opts, cookies_path)

        ffmpeg_cmd = self._build_ffmpeg_command(ffmpeg_path, str(temp_wav))
        
        # Limpar buffers de erro
        self._ytdlp_stderr_buffer = []
        self._ffmpeg_stderr_buffer = []

        ytdlp_process = None
        ffmpeg_process = None
        try:
            self._log(f"🔄 Iniciando pipeline de streaming para: {info.get('title', 'vídeo')}")
            self._progress({"stage": "download", "percent": 0, "speed": "-", "eta": "-"})
            
            # Validar FFmpeg path antes de executar
            ffmpeg_executable = Path(ffmpeg_path)
            if not ffmpeg_executable.exists():
                error_msg = f"FFmpeg não encontrado em: {ffmpeg_path}"
                self._log(f"❌ {error_msg}")
                self._log(f"💡 Verifique o caminho em Configurações → Caminhos → FFmpeg")
                self.last_error = error_msg
                return None, None
            
            try:
                import yt_dlp
                version_in_use = ytdlp_version() or yt_dlp.version.__version__
            except ImportError:
                error_msg = "yt-dlp não encontrado (biblioteca Python ausente)"
                self._log(f"❌ {error_msg}")
                self._log(f"💡 Instale com: pip install yt-dlp")
                self.last_error = error_msg
                return None, None
            
            # Enviar dados NERD de download
            self._progress({
                "stage": "nerd_download",
                "ytdlp_version": version_in_use,
                "format": info.get("format", "bestaudio"),
                "codec": info.get("acodec", "N/A"),
                "cookies": apply_cookies({}, cookies_path),
                "url": url[:60]
            })

            # 3. Iniciar processos em paralelo no mesmo grupo de processos (1 único child_pid no banco)
            try:
                ytdlp_process = start_streaming_ytdlp_subprocess(url, stream_opts, record_in_db=True)
            except Exception as e:
                safe_err = sanitize_cookies_text(str(e), cookies_path)
                self._log(f"❌ Erro ao iniciar yt-dlp: {type(e).__name__}: {safe_err}")
                self.last_error = f"Erro ao iniciar yt-dlp: {safe_err}"
                return None, None

            if ytdlp_process is None:
                self.cancelled = True
                self.last_error = "Processamento cancelado"
                return None, None

            # FFmpeg no MESMO grupo de processos do yt-dlp (sem sobrescrever child_pid no banco).
            # Usa process_group= (Python 3.11+, seguro com threads) em vez de preexec_fn.
            ffmpeg_pg_kwargs: Dict[str, Any] = {}
            if os.name != "nt":
                ffmpeg_pg_kwargs["process_group"] = ytdlp_process.pid

            try:
                ffmpeg_process = subprocess.Popen(
                    ffmpeg_cmd,
                    stdin=ytdlp_process.stdout,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=10**6,  # 1MB buffer
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    **ffmpeg_pg_kwargs,
                )
            except FileNotFoundError as e:
                self._log(f"❌ FFmpeg não encontrado: {ffmpeg_cmd[0]}")
                self._log(f"💡 Verifique em Configurações → Caminhos se o caminho está correto")
                self.last_error = f"FFmpeg não encontrado: {ffmpeg_cmd[0]}"
                stop_child(ytdlp_process)
                return None, None
            except Exception as e:
                self._log(f"❌ Erro ao iniciar FFmpeg: {type(e).__name__}: {e}")
                self.last_error = f"Erro ao iniciar FFmpeg: {str(e)}"
                stop_child(ytdlp_process)
                return None, None

            if not register_child(ffmpeg_process, record_in_db=False):
                stop_child(ytdlp_process)
                self.cancelled = True
                self.last_error = "Processamento cancelado"
                return None, None

            # Permitir que yt-dlp receba SIGPIPE se FFmpeg morrer
            if ytdlp_process.stdout:
                ytdlp_process.stdout.close()

            # 4. Monitor de progresso em threads
            self._download_percent = 0.0
            self._conversion_percent = 0.0
            raw_duration = info.get('duration') if isinstance(info, dict) else None
            try:
                safe_duration = float(raw_duration) if raw_duration is not None else 0.0
            except (TypeError, ValueError):
                safe_duration = 0.0
            if safe_duration < 0:
                safe_duration = 0.0

            self._progress({
                "stage": "conversion",
                "percent": 0,
                "indeterminate": True,
                "speed": "-",
                "size_mb": 0,
                "format": "PCM 16kHz Mono",
                "message": "Convertendo em streaming...",
            })

            ytdlp_thread = threading.Thread(
                target=self._monitor_ytdlp_progress,
                args=(ytdlp_process,),
                daemon=True
            )
            ffmpeg_thread = threading.Thread(
                target=self._monitor_ffmpeg_progress,
                args=(ffmpeg_process, safe_duration),
                daemon=True
            )

            ytdlp_thread.start()
            ffmpeg_thread.start()

            # 5. Aguardar conclusão verificando cancelamento a cada 0.1 s
            while ytdlp_process.poll() is None or ffmpeg_process.poll() is None:
                if self.cancel_check():
                    self.cancelled = True
                    self.last_error = "Processamento cancelado"
                    for proc in (ytdlp_process, ffmpeg_process):
                        try:
                            if proc.poll() is None:
                                proc.terminate()
                        except Exception:
                            pass
                    for proc in (ytdlp_process, ffmpeg_process):
                        try:
                            stop_child(proc)
                        except Exception:
                            pass
                    ytdlp_thread.join(timeout=2.0)
                    ffmpeg_thread.join(timeout=2.0)
                    self._cleanup_temp_files([temp_wav])
                    return None, None
                time.sleep(0.1)

            ytdlp_thread.join(timeout=2.0)
            ffmpeg_thread.join(timeout=2.0)

            if self.cancel_check():
                self.cancelled = True
                self.last_error = "Processamento cancelado"
                self._cleanup_temp_files([temp_wav])
                return None, None

            ytdlp_returncode = ytdlp_process.wait()
            ffmpeg_returncode = ffmpeg_process.wait()

            # 6. Verificar erros com logging detalhado
            if ytdlp_returncode != 0:
                # Usar buffer de stderr (já foi consumido pela thread de monitoramento)
                stderr_lines = self._ytdlp_stderr_buffer
                
                # Log detalhado do erro
                self._log(f"❌ yt-dlp falhou com código de retorno: {ytdlp_returncode}")
                
                if stderr_lines:
                    self._log(f"   Erro completo do yt-dlp ({len(stderr_lines)} linhas):")
                    # Mostrar até 25 linhas do erro
                    for line in stderr_lines[-25:]:
                        if line.strip():
                            self._log(f"   | {line.strip()}")
                    
                    stderr = sanitize_cookies_text('\n'.join(stderr_lines), cookies_path)
                    self.last_error = f"Falha no download: {stderr[:500]}"
                else:
                    self._log("   (stderr vazio - nenhuma mensagem de erro capturada)")
                    self.last_error = f"Falha no download (código {ytdlp_returncode}, sem mensagem)"
                
                self._cleanup_temp_files([temp_wav])
                return None, None

            if ffmpeg_returncode != 0:
                stderr_lines = list(self._ffmpeg_stderr_buffer)
                stderr = "\n".join(stderr_lines)

                self._log(f"❌ FFmpeg falhou com código de retorno: {ffmpeg_returncode}")

                if stderr.strip():
                    self._log("   Erro do FFmpeg:")
                    for line in stderr_lines[-10:]:
                        if line.strip():
                            self._log(f"   | {line.strip()}")
                    self.last_error = f"Falha na conversão: {stderr[:500]}"
                else:
                    self.last_error = f"Falha na conversão (código {ffmpeg_returncode})"

                self._cleanup_temp_files([temp_wav])
                return None, None

            # 7. Validar WAV antes de publicar o arquivo final e informar 100%
            from core.audio import AudioProcessor

            if not temp_wav.exists() or not AudioProcessor.validate_asr_wav(str(temp_wav)):
                diag_lines = [
                    ln for ln in self._ffmpeg_stderr_buffer
                    if any(tok in ln.lower() for tok in ("partial file", "output file is empty", "invalid", "error", "moov"))
                ]
                diag_tail = diag_lines[-5:] if diag_lines else self._ffmpeg_stderr_buffer[-5:]
                self._log("❌ Streaming produziu WAV vazio ou inválido; descartando temporário.")
                for ln in diag_tail:
                    if ln.strip():
                        self._log(f"   | {ln.strip()}")
                diag_text = " | ".join(ln.strip() for ln in diag_tail if ln.strip())
                self.last_error = (
                    f"Arquivo WAV vazio ou inválido no streaming: {diag_text[:400]}"
                    if diag_text
                    else "Arquivo WAV vazio ou inválido no streaming"
                )
                self._cleanup_temp_files([temp_wav])
                return None, None

            # Publicar arquivo final atomicamente somente após validação
            os.replace(str(temp_wav), str(output_wav))
            try:
                size_mb = round(output_wav.stat().st_size / (1024 * 1024), 2)
            except OSError:
                size_mb = 0.0
            self._progress({
                "stage": "download",
                "percent": 100,
                "indeterminate": False,
                "speed": "-",
                "eta": "0s",
                "download_active": False,
            })
            self._progress({
                "stage": "conversion",
                "percent": 100,
                "indeterminate": False,
                "speed": "-",
                "size_mb": size_mb,
                "format": "PCM 16kHz Mono",
                "message": "Concluído",
            })
            self._log(f"✅ Pipeline concluído: {output_wav.name}")
            return str(output_wav), info

        except Exception as e:
            import traceback
            
            error_type = type(e).__name__
            error_msg = str(e)
            self.last_error = f"{error_type}: {error_msg}"
            
            # Log detalhado
            self._log(f"❌ Erro no pipeline de streaming: {error_type}")
            self._log(f"   Mensagem: {error_msg}")
            
            # Se for erro de arquivo não encontrado, sugerir solução
            if "WinError 2" in error_msg or "FileNotFoundError" in error_type:
                self._log(f"   FFmpeg path usado: {ffmpeg_path}")
                self._log(f"   💡 Verifique se o caminho está correto em Configurações → Caminhos")
            
            # Log técnico completo (primeiras 8 linhas do traceback)
            error_details = traceback.format_exc()
            self._log(f"   Detalhes técnicos:")
            for i, line in enumerate(error_details.split('\n')[:8]):
                if line.strip():
                    self._log(f"      {line.strip()}")
            
            self._cleanup_temp_files([temp_wav])
            
            # Cleanup de processos se ainda estiverem rodando
            try:
                if ytdlp_process is not None:
                    stop_child(ytdlp_process)
                if ffmpeg_process is not None:
                    stop_child(ffmpeg_process)
            except Exception:
                pass
            
            return None, None
        finally:
            if ytdlp_process is not None and ytdlp_process.stdin is not None:
                try:
                    ytdlp_process.stdin.close()
                except Exception:
                    pass
            for proc in (ytdlp_process, ffmpeg_process):
                if proc is not None:
                    try:
                        if proc.poll() is None:
                            stop_child(proc)
                    finally:
                        unregister_child(proc)

    def _build_ytdlp_command(
        self, url: str, cookies_path: Optional[str], best_quality: bool = False
    ) -> list:
        """Construir comando yt-dlp para streaming via stdout"""
        import shutil
        import sys
        from core.downloader import Downloader

        # Estratégia 1: Tentar encontrar executável standalone
        ytdlp_exe = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
        
        if ytdlp_exe:
            # Executável standalone encontrado - usar direto (melhor performance)
            cmd = [ytdlp_exe]
        else:
            # Executável não encontrado - usar como módulo Python
            # Isso SEMPRE funciona se a biblioteca está instalada
            python_exe = sys.executable
            cmd = [python_exe, "-m", "yt_dlp"]
        
        fmt = Downloader.audio_format_spec(best_quality)

        # Adicionar argumentos
        cmd.extend([
            "--format", fmt,
            "--output", "-",  # stdout
            "--no-playlist",
            "--progress",  # Mostrar progresso
            "--newline",  # Uma linha por update
            "--no-warnings",
            "--extractor-retries", "3",
            "--fragment-retries", "3",
        ])
        if best_quality:
            # Prefer higher bitrate / sample rate when available
            cmd.extend(["-S", "abr,asr"])

        # Cookies are never passed on argv (stdin JSON only via start_streaming_ytdlp_subprocess).

        # Headers mais completos para contornar bloqueios
        cmd.extend([
            "--add-header", "User-Agent:Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "--add-header", "Accept:text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "--add-header", "Accept-Language:en-us,en;q=0.5",
            "--add-header", "Sec-Fetch-Mode:navigate",
        ])

        cmd.append(url)
        return cmd

    def _build_ffmpeg_command(self, ffmpeg_path: str, output_file: str) -> list:
        """Construir comando FFmpeg para receber de stdin"""
        
        # Normalizar path (resolve relativo para absoluto)
        ffmpeg_exe = str(Path(ffmpeg_path).resolve())
        
        return [
            ffmpeg_exe,
            "-y",
            "-i", "pipe:0",  # stdin
            "-vn",  # Sem vídeo
            "-ar", "16000",
            "-ac", "1",
            "-c:a", "pcm_s16le",
            "-loglevel", "info",  # Changed from error to info for progress
            "-stats",  # Mostrar estatísticas de progresso
            "-progress", "pipe:2",  # Send progress to stderr
            output_file
        ]


    def _get_video_info(self, url: str, cookies_path: Optional[str]) -> Optional[Dict[str, Any]]:
        """Extrair metadados sem baixar via subprocesso yt-dlp (cancelável)."""
        try:
            ydl_opts: Dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
            }

            apply_cookies(ydl_opts, cookies_path)

            info = run_ytdlp_subprocess(
                "extract_info",
                url,
                ydl_opts,
                cancel_check=self.cancel_check,
                download=False,
                record_in_db=True,
            )
            return info if isinstance(info, dict) else None
        except DownloadSubprocessCancelled:
            self.cancelled = True
            return None
        except Exception as e:
            safe_err = sanitize_cookies_text(str(e), cookies_path)
            self._log(f"❌ Erro ao obter metadados: {safe_err}")
            return None

    def _monitor_ytdlp_progress(self, process: subprocess.Popen):
        """Monitorar stderr do yt-dlp para progresso de download"""
        try:
            for line in iter(process.stderr.readline, b''):
                try:
                    line_str = line.decode('utf-8', errors='replace').strip()
                    
                    # Salvar linha no buffer para erro reporting
                    if line_str:
                        self._ytdlp_stderr_buffer.append(line_str)
                    
                    # Formato: [download]  45.2% of 10.50MiB at 2.30MiB/s ETA 00:03
                    if '[download]' in line_str and '%' in line_str:
                        match = re.search(r'(\d+\.?\d*)%', line_str)
                        if match:
                            percent = float(match.group(1))
                            clamped = min(99, max(int(self._download_percent), int(percent)))
                            self._download_percent = float(clamped)

                            # Extrair velocidade e ETA
                            speed = "-"
                            eta = "-"

                            speed_match = re.search(r'at\s+([\d.]+\w+/s)', line_str)
                            if speed_match:
                                speed = speed_match.group(1)

                            eta_match = re.search(r'ETA\s+([\d:]+)', line_str)
                            if eta_match:
                                eta = eta_match.group(1)

                            self._progress({
                                "stage": "download",
                                "percent": clamped,
                                "indeterminate": False,
                                "speed": speed,
                                "eta": eta,
                                "download_active": True,
                            })
                    elif '[download]' in line_str and 'at ' in line_str:
                        speed = "-"
                        speed_match = re.search(r'at\s+([\d.]+\w+/s)', line_str)
                        if speed_match:
                            speed = speed_match.group(1)
                        self._progress({
                            "stage": "download",
                            "percent": 0,
                            "indeterminate": True,
                            "speed": speed,
                            "eta": "-",
                            "download_active": True,
                        })
                
                except Exception:
                    continue
                    
        except Exception:
            pass

    def _monitor_ffmpeg_progress(self, process: subprocess.Popen, duration: Optional[float]):
        """Monitorar stderr do FFmpeg para progresso de conversão"""
        try:
            try:
                known_duration = float(duration) if duration is not None else 0.0
            except (TypeError, ValueError):
                known_duration = 0.0
            if known_duration < 0:
                known_duration = 0.0

            duration_re = re.compile(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)')
            time_re = re.compile(r'time=\s*(\d+):(\d+):(\d+(?:\.\d+)?)')

            for line in iter(process.stderr.readline, ''):
                try:
                    line_str = line.strip()

                    # Salvar linha no buffer para erro reporting
                    if line_str:
                        self._ffmpeg_stderr_buffer.append(line_str)

                    if known_duration <= 0:
                        dur_match = duration_re.search(line_str)
                        if dur_match:
                            parsed = (
                                int(dur_match.group(1)) * 3600.0
                                + int(dur_match.group(2)) * 60.0
                                + float(dur_match.group(3))
                            )
                            if parsed > 0:
                                known_duration = parsed

                    # Formato: size=    1024kB time=00:01:30.00 bitrate= 93.0kbits/s speed=1.5x
                    if 'time=' in line_str:
                        time_match = time_re.search(line_str)
                        if time_match:
                            hours = int(time_match.group(1))
                            minutes = int(time_match.group(2))
                            seconds = float(time_match.group(3))

                            current_time = hours * 3600.0 + minutes * 60.0 + seconds

                            # Extrair velocidade de conversão
                            speed = "-"
                            speed_match = re.search(r'speed=\s*([\d.]+)x', line_str)
                            if speed_match:
                                speed = f"{speed_match.group(1)}x"

                            # Extrair tamanho
                            size_mb = 0.0
                            size_match = re.search(r'size=\s*(\d+)kB', line_str)
                            if size_match:
                                size_mb = int(size_match.group(1)) / 1024.0  # KB to MB

                            if known_duration > 0:
                                percent = min(
                                    99,
                                    max(int(self._conversion_percent), int((current_time / known_duration) * 100)),
                                )
                                self._conversion_percent = float(percent)
                                self._progress({
                                    "stage": "conversion",
                                    "percent": percent,
                                    "indeterminate": False,
                                    "speed": speed,
                                    "size_mb": round(size_mb, 1),
                                    "format": "PCM 16kHz Mono",
                                })
                            else:
                                self._progress({
                                    "stage": "conversion",
                                    "percent": 0,
                                    "indeterminate": True,
                                    "speed": speed,
                                    "size_mb": round(size_mb, 1),
                                    "format": "PCM 16kHz Mono",
                                })

                except Exception:
                    continue

        except Exception:
            pass


    def _cleanup_temp_files(self, files: list):
        """Limpar arquivos temporários"""
        for file in files:
            try:
                if isinstance(file, Path) and file.exists():
                    file.unlink()
            except Exception:
                pass
