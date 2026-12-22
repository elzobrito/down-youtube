"""Dedicated yt-dlp subprocess runner (contract sections 6 & 5.3).

All yt-dlp execution (audio/video download, streaming metadata/pipe, and playlist/generic
expansion) runs inside a child process in its own process group (`start_new_session=True`),
receiving options via stdin JSON (never on the command line, so cookies never appear in argv).

Protocol (parent <-> child):
  - Parent writes one JSON line to child stdin and flushes WITHOUT closing stdin.
  - Child starts a daemon parent-death watcher blocking on `sys.stdin.read(1)`: if the parent
    dies abruptly (e.g. SIGKILL), the pipe hits EOF and the child terminates its own process group.
  - Child emits JSON Lines on stdout (`progress`, `log`, `before_download`, `result`, `error`),
    except in `op='stream'` where stdout carries raw media bytes and stderr carries status/progress.
  - Parent reads stdout and stderr concurrently so pipe buffers never deadlock, polling
    `cancel_check` every <= 0.1 s and terminating the entire process group on cancel/timeout.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from config import Config
from utils.runtime_stats import (
    new_process_group_kwargs,
    register_child,
    stop_child,
    unregister_child,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class DownloadSubprocessCancelled(Exception):
    """Raised when a yt-dlp subprocess is cancelled via cancel_check or shutdown."""


class DownloadSubprocessPaused(Exception):
    """Raised when a yt-dlp subprocess is stopped to be resumed later."""


class DownloadSubprocessChanged(Exception):
    """The server no longer offers the file that was being resumed, or it could not be checked."""


class DownloadSubprocessError(RuntimeError):
    """Raised when a yt-dlp subprocess fails (carries download vs conversion stage)."""

    def __init__(
        self,
        message: str,
        *,
        stage: str = "download",
        is_postprocessing: bool = False,
        is_download_error: bool = True,
    ):
        super().__init__(message)
        self.stage = stage
        self.is_postprocessing = bool(is_postprocessing)
        self.is_download_error = bool(is_download_error)


class PausedDownload:
    """Partial files of one paused job: <output_dir>/.pausados/<job_id>/.

    A small record in the data folder says where they are, so a partial is always
    found and removed, even after its job is gone.
    """

    FOLDER = ".pausados"

    def __init__(self, job_id: str):
        self.job_id = str(job_id)
        if not self.job_id or Path(self.job_id).name != self.job_id or self.job_id in (".", ".."):
            raise ValueError(f"Invalid job id: {job_id!r}")

    @staticmethod
    def _records() -> Path:
        from config import Config

        return Config().data_dir / "paused_downloads"

    @property
    def _record(self) -> Path:
        return self._records() / f"{self.job_id}.json"

    @classmethod
    def job_ids(cls) -> List[str]:
        try:
            return [p.stem for p in cls._records().iterdir() if p.suffix == ".json"]
        except OSError:
            return []

    def _load(self) -> Optional[Dict[str, Any]]:
        try:
            data = json.loads(self._record.read_text(encoding="utf-8"))
            folder = Path(data["folder"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if folder.name != self.job_id or folder.parent.name != self.FOLDER or folder.is_symlink():
            return None
        return {"folder": folder, "known": data.get("known") or {}}

    def exists(self) -> bool:
        data = self._load()
        return bool(data and data["folder"].is_dir())

    def save(self, output_dir, files, known: Dict[str, Dict[str, Any]]) -> int:
        """Move the files of this attempt aside. `known`: identity of each track, by name."""
        from config import assert_write_allowed

        folder = assert_write_allowed(Path(output_dir).absolute() / self.FOLDER / self.job_id)
        self.discard()
        self._records().mkdir(parents=True, exist_ok=True)
        self._record.write_text(json.dumps({"folder": str(folder), "known": known}), encoding="utf-8")
        try:
            folder.mkdir(parents=True)
            total = 0
            for path in files:
                total += path.stat().st_size
                os.replace(path, folder / path.name)
            return total
        except OSError:
            self.discard()
            raise

    def restore(self, output_dir):
        """Put the files back. Returns (paths, known); ([], {}) when there is nothing to resume."""
        data = self._load()
        restored: List[Path] = []
        if data:
            try:
                for path in sorted(data["folder"].iterdir()):
                    target = Path(output_dir).absolute() / path.name
                    if path.is_file() and not target.exists():
                        os.replace(path, target)
                        restored.append(target)
            except OSError:
                for path in restored:
                    path.unlink(missing_ok=True)
                restored = []
        self.discard()
        return restored, (data["known"] if restored else {})

    def discard(self) -> None:
        data = self._load()
        if data and data["folder"].is_dir():
            try:
                for path in data["folder"].iterdir():
                    path.unlink(missing_ok=True)
                data["folder"].rmdir()
            except OSError:
                return  # the record stays for the next attempt
        if data:
            try:
                data["folder"].parent.rmdir()
            except OSError:
                pass  # other paused jobs use it
        self._record.unlink(missing_ok=True)


BROWSER_PREFIX = "browser:"


def apply_cookies(ydl_opts: Dict[str, Any], cookies: Optional[str]) -> bool:
    """Set the yt-dlp cookie option from a file path or a "browser:<name>" reference.

    Browser cookies are read by the yt-dlp child, in memory only.
    """
    reference = str(cookies or "")
    if reference.startswith(BROWSER_PREFIX):
        ydl_opts["cookiesfrombrowser"] = [reference[len(BROWSER_PREFIX):]]
        return True
    if reference and os.path.exists(reference):
        ydl_opts["cookiefile"] = reference
        return True
    return False


def sanitize_cookies_text(text: str, cookies_path: Optional[str] = None) -> str:
    """Remove any occurrence of cookies_path (or its basename) from log/error strings."""
    if not text:
        return ""
    out = str(text)
    if cookies_path:
        cp = str(cookies_path)
        out = out.replace(cp, "<cookies>")
        base = os.path.basename(cp)
        if base and len(base) >= 4:
            out = out.replace(base, "<cookies>")
    return out


def _sanitize_info_dict(info: Any) -> Any:
    """Keep JSON-serializable metadata fields from yt-dlp info dict (strip callables/huge blobs)."""
    if info is None:
        return None
    if isinstance(info, (str, int, float, bool)):
        return info
    if isinstance(info, list):
        return [_sanitize_info_dict(x) for x in info]
    if isinstance(info, dict):
        out = {}
        for k, v in info.items():
            if k in ("http_headers", "formats", "thumbnails", "automatic_captions", "subtitles", "heatmap", "chapters"):
                # Keep only lightweight fields needed by the app
                continue
            if k == "requested_downloads" and isinstance(v, list):
                out[k] = [
                    {
                        rk: rv
                        for rk, rv in item.items()
                        if rk in ("filepath", "_filename", "ext", "id", "title")
                        and isinstance(rv, (str, int, float, bool, type(None)))
                    }
                    for item in v
                    if isinstance(item, dict)
                ]
                continue
            if k == "entries" and isinstance(v, list):
                slim_entries = []
                for e in v:
                    if not isinstance(e, dict):
                        slim_entries.append(e)
                        continue
                    item = {
                        ek: ev
                        for ek, ev in e.items()
                        if ek in (
                            "id", "url", "webpage_url", "original_url", "title", "duration",
                            "channel", "uploader", "playlist_uploader", "thumbnail",
                            "extractor", "extractor_key", "ie_key", "_type",
                        )
                        and isinstance(ev, (str, int, float, bool, type(None)))
                    }
                    # Preserve first thumbnail URL from flat playlist entries (YouTube returns only `thumbnails`)
                    raw_thumbs = e.get("thumbnails")
                    if isinstance(raw_thumbs, list):
                        for t in raw_thumbs:
                            if isinstance(t, dict) and t.get("url"):
                                item["thumbnails"] = [{"url": str(t["url"])}]
                                break
                    slim_entries.append(item)
                out[k] = slim_entries
                continue
            if isinstance(v, (str, int, float, bool, type(None))):
                out[k] = v
            elif isinstance(v, (list, dict)) and k in ("requested_formats",):
                continue
        return out
    return str(info)


_emit_lock = threading.Lock()


def _child_emit(payload: Dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, default=str)
    with _emit_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def _read_range(ydl, info: Dict[str, Any], first: int, last: int):
    """Read part of the remote file. Returns (bytes, identity); raises when the server cannot."""
    from yt_dlp.networking import Request

    if info.get("protocol") not in ("http", "https") or info.get("fragments"):
        raise ValueError("not a single file")
    headers = {**(info.get("http_headers") or {}), "Accept-Encoding": "identity", "Range": f"bytes={first}-{last}"}
    with ydl.urlopen(Request(info["url"], headers=headers)) as answer:
        offered = re.fullmatch(rf"bytes {first}-{last}/(\d+)", str(answer.headers.get("Content-Range")).strip())
        if answer.status != 206 or not offered:
            raise ValueError("range refused")
        return answer.read(), {"size": int(offered[1]), "etag": answer.headers.get("ETag"),
                               "modified": answer.headers.get("Last-Modified")}


def _identify(ydl, info: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Ask for one byte past the start, as a resume would. None when resuming is not possible."""
    try:
        return _read_range(ydl, info, 1, 1)[1]
    except Exception:
        return None


SAMPLES, SAMPLE_BYTES = 4, 256 * 1024


def _same_file(ydl, info: Dict[str, Any], path: Path, known: Dict[str, Any]) -> bool:
    """Whether `path` (whole, or its first `known["bytes"]`) is still what the server offers.

    Two files may have the same size, so samples from start to end are compared too. Up to
    1 MB everything is compared.
    """
    length = int(known["bytes"])
    step = max(0, length - SAMPLE_BYTES) / (SAMPLES - 1)
    try:
        with open(path, "rb") as local:
            for first in sorted({round(step * i) for i in range(SAMPLES)}):
                local.seek(first)
                mine = local.read(min(SAMPLE_BYTES, length - first))
                theirs, now = _read_range(ydl, info, first, first + len(mine) - 1)
                if mine != theirs or (length != now["size"] if known["whole"] else length > now["size"]):
                    return False
                if any(known.get(k) and now[k] and known[k] != now[k] for k in now):
                    return False
        return True
    except Exception:
        return False


class _FileChanged(Exception):
    """Stops yt-dlp in the child: the parent starts the download over."""


def _start_parent_death_watcher() -> None:
    """Block on raw fd 0 EOF; if parent dies abruptly (SIGKILL), kill our own process group.

    Uses os.read(0, 1) instead of sys.stdin.buffer.read(1) so Python interpreter
    shutdown never contends for <_io.BufferedReader name='<stdin>'> lock.
    """

    def _watch():
        try:
            while True:
                chunk = os.read(0, 1)
                if not chunk:
                    break
        except Exception:
            pass
        # Parent closed stdin or died -> terminate our whole process group
        if os.name != "nt":
            try:
                os.killpg(os.getpgrp(), signal.SIGTERM)
            except OSError:
                pass
            time.sleep(0.2)
            try:
                os.killpg(os.getpgrp(), signal.SIGKILL)
            except OSError:
                pass
        os._exit(1)

    t = threading.Thread(target=_watch, name="ytdlp-parent-watcher", daemon=True)
    t.start()


def _child_is_postprocessing_error(exc: BaseException) -> bool:
    import yt_dlp

    pp_cls = getattr(getattr(yt_dlp, "utils", None), "PostProcessingError", None)
    if pp_cls is None:
        return False
    if isinstance(exc, pp_cls):
        return True
    exc_info = getattr(exc, "exc_info", None)
    if isinstance(exc_info, tuple) and len(exc_info) >= 2 and isinstance(exc_info[1], pp_cls):
        return True
    cause = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
    return isinstance(cause, pp_cls)


def _child_main() -> int:
    """Entry point executed inside the isolated yt-dlp subprocess."""
    raw_req = sys.stdin.buffer.readline()
    if not raw_req:
        return 2
    try:
        req = json.loads(raw_req.decode("utf-8"))
    except Exception as exc:
        _child_emit({"type": "error", "stage": "download", "message": f"Invalid request JSON: {exc}"})
        return 2

    # Start parent-death watcher AFTER reading the single request line
    _start_parent_death_watcher()

    op = req.get("op")
    url = str(req.get("url") or "")
    opts = dict(req.get("ydl_opts") or {})
    cookies_path = opts.get("cookiefile")

    if op == "stream":
        # Streaming mode: invoke yt-dlp CLI writing media bytes to stdout, using a 0600 temp
        # config/cookiefile via yt-dlp Python API (never exposing cookies on argv).
        import yt_dlp

        # Configure yt-dlp to write to stdout ('-')
        stream_opts = dict(opts)
        stream_opts["outtmpl"] = "-"
        stream_opts["logtostderr"] = True
        stream_opts["quiet"] = False
        stream_opts["no_warnings"] = True
        stream_opts["noprogress"] = False
        stream_opts["progress_with_newline"] = True
        try:
            with yt_dlp.YoutubeDL(stream_opts) as ydl:
                ydl.download([url])
            return 0
        except Exception as exc:
            sys.stderr.write(sanitize_cookies_text(str(exc), cookies_path) + "\n")
            sys.stderr.flush()
            return 1

    import yt_dlp

    class _SubprocessLogger:
        def debug(self, msg):
            pass

        def warning(self, msg):
            _child_emit({"type": "log", "level": "warning", "message": sanitize_cookies_text(str(msg), cookies_path)})

        def error(self, msg):
            _child_emit({"type": "log", "level": "error", "message": sanitize_cookies_text(str(msg), cookies_path)})

    opts.setdefault("logger", _SubprocessLogger())

    if op == "extract_info":
        download_flag = bool(req.get("download", False))
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                if opts.get("extract_flat"):
                    # Consultas correm juntas e podem ser canceladas: não regravar o arquivo do usuário.
                    ydl.save_cookies = lambda: None
                info = ydl.extract_info(url, download=download_flag)
            _child_emit({"type": "result", "ok": True, "info": _sanitize_info_dict(info)})
            return 0
        except Exception as exc:
            is_pp = _child_is_postprocessing_error(exc)
            is_dl = isinstance(exc, getattr(yt_dlp.utils, "DownloadError", Exception))
            _child_emit(
                {
                    "type": "error",
                    "stage": "conversion" if is_pp else "download",
                    "is_postprocessing": is_pp,
                    "is_download_error": is_dl,
                    "message": sanitize_cookies_text(str(exc), cookies_path),
                }
            )
            return 1

    if op == "fetch_captions":
        from core.captions import select_best_language_key

        req_lang = str(opts.pop("caption_requested_language", "") or "auto")
        allow_author = bool(opts.pop("caption_allow_author", True))
        allow_auto = bool(opts.pop("caption_allow_auto", True))
        opts["skip_download"] = True

        def _extract_captions_with_opts(ydl_cfg):
            with yt_dlp.YoutubeDL(ydl_cfg) as ydl:
                ydl.save_cookies = lambda: None
                info = ydl.extract_info(url, download=False)
                if not isinstance(info, dict):
                    return {"info": {}, "candidates": [], "reason": "Nenhuma informação de vídeo encontrada."}

                subs_map = info.get("subtitles") if isinstance(info.get("subtitles"), dict) else {}
                auto_map = info.get("automatic_captions") if isinstance(info.get("automatic_captions"), dict) else {}

                candidates = []
                refused = 0
                sources = []
                if allow_author:
                    sources.append(("caption_author", subs_map))
                if allow_auto:
                    sources.append(("caption_auto", auto_map))

                preferred_exts = ("vtt", "srt", "json3")
                for source_kind, track_map in sources:
                    if not track_map:
                        continue
                    wanted = req_lang
                    if source_kind == "caption_auto" and req_lang == "auto":
                        wanted = str(info.get("language") or "auto")  # the others are dubbings or translations
                    matching_langs = select_best_language_key(list(track_map.keys()), wanted)
                    for lang_key in matching_langs[:2]:
                        formats = track_map.get(lang_key) or []
                        if not isinstance(formats, list):
                            continue
                        ordered = []
                        for pext in preferred_exts:
                            for entry in formats:
                                if not isinstance(entry, dict) or "m3u8" in str(entry.get("protocol") or ""):
                                    continue  # a playlist of addresses, not the caption itself
                                if str(entry.get("ext") or "").lower() == pext and entry.get("url"):
                                    ordered.append((pext, entry))
                        for pext, entry in ordered[:2]:
                            try:
                                from yt_dlp.networking import Request
                                hdrs = entry.get("http_headers") or info.get("http_headers") or {}
                                with ydl.urlopen(Request(str(entry["url"]), headers=hdrs)) as resp:
                                    raw_bytes = resp.read(5 * 1024 * 1024)
                                content = raw_bytes.decode("utf-8", errors="replace")
                                candidates.append(
                                    {
                                        "source_kind": source_kind,
                                        "language": str(lang_key),
                                        "ext": pext,
                                        "content": content,
                                    }
                                )
                                break  # one downloaded format per (source_kind, lang_key)
                            except Exception:
                                refused += 1
                                continue

                reason = ""
                if not candidates:
                    if refused:
                        reason = "A legenda existe, mas o site não a entregou agora."
                    elif not subs_map and not auto_map:
                        reason = "O vídeo não possui legendas disponíveis."
                    elif allow_author and not allow_auto and not subs_map:
                        reason = "O vídeo não possui legenda publicada pelo autor."
                    else:
                        reason = f"Nenhuma legenda disponível no idioma solicitado ({req_lang})."
                return {
                    "info": _sanitize_info_dict(info),
                    "candidates": candidates,
                    "reason": reason,
                    # Any track of the allowed kinds, in any language. The chat replay is not a caption.
                    "tracks": any(key != "live_chat" for _, track_map in sources for key in track_map),
                }

        retry_without_cookies = bool(req.get("retry_without_cookies", True))
        try:
            payload = _extract_captions_with_opts(opts)
            _child_emit({"type": "result", "ok": True, "info": payload})
            return 0
        except yt_dlp.utils.DownloadError as exc:
            if not cookies_path or not retry_without_cookies:
                _child_emit(
                    {
                        "type": "error",
                        "stage": "download",
                        "is_postprocessing": False,
                        "is_download_error": True,
                        "message": sanitize_cookies_text(str(exc), cookies_path),
                    }
                )
                return 1
            anonymous = dict(opts)
            anonymous.pop("cookiefile", None)
            try:
                payload = _extract_captions_with_opts(anonymous)
                _child_emit({"type": "result", "ok": True, "info": payload})
                return 0
            except Exception as exc2:
                _child_emit(
                    {
                        "type": "error",
                        "stage": "download",
                        "is_postprocessing": False,
                        "is_download_error": isinstance(exc2, yt_dlp.utils.DownloadError),
                        "message": sanitize_cookies_text(str(exc2), cookies_path),
                    }
                )
                return 1
        except Exception as exc:
            _child_emit(
                {
                    "type": "error",
                    "stage": "download",
                    "is_postprocessing": False,
                    "is_download_error": False,
                    "message": sanitize_cookies_text(str(exc), cookies_path),
                }
            )
            return 1

    if op == "download":
        asked = set()
        resumed = dict(req.get("resume") or {})

        def _ask_resume(name, info):
            _child_emit({"type": "resumable", "filename": name, "value": _identify(ydl, info)})

        def _check_resumed(d):
            """Once per file, before anything new is kept after what was already there."""
            known = resumed.pop(os.path.basename(str(d.get("filename") or "")), None)
            if known is None:
                return
            active = d.get("status") == "downloading"
            if active and (d.get("downloaded_bytes") or 0) < known["bytes"]:
                return  # the server sent it from the start
            path = Path(d["tmpfilename"] if active else d["filename"])
            if not _same_file(ydl, d.get("info_dict") or {}, path, known):
                _child_emit({"type": "changed", "filename": d["filename"]})
                raise _FileChanged(path.name)

        def _progress_hook(d):
            if not isinstance(d, dict):
                return
            _check_resumed(d)
            name = d.get("filename")
            if req.get("check_resume") and d.get("status") == "downloading" and name not in asked:
                asked.add(name)
                threading.Thread(target=_ask_resume, args=(name, dict(d.get("info_dict") or {})), daemon=True).start()
            slim = {
                k: d.get(k)
                for k in (
                    "status",
                    "downloaded_bytes",
                    "total_bytes",
                    "total_bytes_estimate",
                    "speed",
                    "eta",
                    "_percent_str",
                    "_speed_str",
                    "_eta_str",
                    "filename",
                )
                if k in d
            }
            if isinstance(d.get("info_dict"), dict):
                slim["info_dict"] = {
                    k: d["info_dict"].get(k)
                    for k in ("id", "title", "vcodec", "acodec", "ext")
                    if k in d["info_dict"]
                }
            _child_emit({"type": "progress", "data": slim})

        def _before_download(info, *, incomplete=False):
            if isinstance(info, dict) and info.get("id"):
                _child_emit(
                    {
                        "type": "before_download",
                        "video_id": str(info["id"]),
                        "ext": info.get("ext"),
                        "incomplete": bool(incomplete),
                    }
                )
            return None

        opts["progress_hooks"] = [_progress_hook]
        opts["match_filter"] = _before_download

        retry_without_cookies = bool(req.get("retry_without_cookies", True))
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
            _child_emit({"type": "result", "ok": True, "info": _sanitize_info_dict(info)})
            return 0
        except yt_dlp.utils.DownloadError as exc:
            is_pp = _child_is_postprocessing_error(exc)
            if is_pp or not cookies_path or not retry_without_cookies:
                _child_emit(
                    {
                        "type": "error",
                        "stage": "conversion" if is_pp else "download",
                        "is_postprocessing": is_pp,
                        "is_download_error": True,
                        "message": sanitize_cookies_text(str(exc), cookies_path),
                    }
                )
                return 1
            # Single retry without cookies (preserves existing behavior)
            _child_emit(
                {
                    "type": "log",
                    "level": "warning",
                    "message": "⚠️ Download com cookies falhou. Tentando novamente sem cookies...",
                }
            )
            anonymous = dict(opts)
            anonymous.pop("cookiefile", None)
            try:
                with yt_dlp.YoutubeDL(anonymous) as ydl:
                    info = ydl.extract_info(url, download=True)
                _child_emit({"type": "result", "ok": True, "info": _sanitize_info_dict(info)})
                return 0
            except Exception as exc2:
                is_pp2 = _child_is_postprocessing_error(exc2)
                _child_emit(
                    {
                        "type": "error",
                        "stage": "conversion" if is_pp2 else "download",
                        "is_postprocessing": is_pp2,
                        "is_download_error": isinstance(exc2, yt_dlp.utils.DownloadError),
                        "message": sanitize_cookies_text(str(exc2), cookies_path),
                    }
                )
                return 1
        except Exception as exc:
            is_pp = _child_is_postprocessing_error(exc)
            _child_emit(
                {
                    "type": "error",
                    "stage": "conversion" if is_pp else "download",
                    "is_postprocessing": is_pp,
                    "is_download_error": False,
                    "message": sanitize_cookies_text(str(exc), cookies_path),
                }
            )
            return 1

    _child_emit({"type": "error", "stage": "download", "message": f"Unknown op: {op!r}"})
    return 2


# Which yt-dlp the downloads use. app/components.py installs and restores versions; the choice is read here,
# without importing app, which would import this module again (also inside the child process).


def ytdlp_folder() -> Path:
    return Path(Config().data_dir) / "components"


def version_numbers(version: Any) -> tuple:
    """PyPI writes 2026.2.4 and yt-dlp itself, 2026.02.04."""
    return tuple(map(int, re.findall(r"\d+", str(version or ""))))


def bundled_ytdlp() -> Optional[str]:
    try:
        return importlib.metadata.version("yt-dlp")
    except importlib.metadata.PackageNotFoundError:
        return None


def ytdlp_record() -> Dict[str, Any]:
    """What the last update wrote; empty if there is none or it is damaged."""
    try:
        record = json.loads((ytdlp_folder() / "yt-dlp.json").read_text(encoding="utf-8"))
        return record if isinstance(record, dict) else {}
    except (OSError, ValueError):
        return {}


def usable_ytdlp(entry: Any) -> Optional[Path]:
    if not isinstance(entry, dict) or not re.fullmatch(r"yt-dlp-[\w.-]+", str(entry.get("folder") or "")):
        return None
    folder = ytdlp_folder() / entry["folder"]
    return folder if (folder / "yt_dlp" / "__init__.py").is_file() else None


def ytdlp_dir() -> Optional[Path]:
    """Folder of the downloaded version, for PYTHONPATH. None: the bundled one is used."""
    record = ytdlp_record()
    folder = usable_ytdlp(record)
    # A new installation of the application may bring a yt-dlp newer than the one downloaded before.
    return folder if folder and version_numbers(record.get("version")) > version_numbers(bundled_ytdlp()) else None


def ytdlp_version() -> Optional[str]:
    """Version the next downloads will use."""
    return ytdlp_record()["version"] if ytdlp_dir() else bundled_ytdlp()


def _build_subprocess_env() -> Dict[str, str]:
    env = os.environ.copy()
    paths = [path for path in env.get("PYTHONPATH", "").split(os.pathsep) if path]
    if str(REPO_ROOT) not in paths:
        paths.insert(0, str(REPO_ROOT))
    updated = ytdlp_dir()  # the version the user downloaded comes before the bundled one
    if updated:
        paths.insert(0, str(updated))
    env["PYTHONPATH"] = os.pathsep.join(paths)
    return env


def run_ytdlp_subprocess(
    op: str,
    url: str,
    ydl_opts: Dict[str, Any],
    *,
    download: bool = False,
    retry_without_cookies: bool = True,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    before_download_callback: Optional[Callable[[Any], None]] = None,
    on_match: Optional[Callable[[Dict[str, Any]], None]] = None,
    logger: Optional[Callable[[str], None]] = None,
    on_log: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    pause_check: Optional[Callable[[], bool]] = None,
    on_resumable: Optional[Callable[[str, Optional[Dict[str, Any]]], None]] = None,
    resume: Optional[Dict[str, Dict[str, Any]]] = None,
    timeout_seconds: Optional[float] = None,
    record_in_db: bool = True,
) -> Optional[Dict[str, Any]]:
    """Run a yt-dlp operation in an isolated child process group and return the info dict.

    - Never passes cookies or options on argv (transmitted over stdin JSON).
    - Reads stdout and stderr concurrently (no pipe buffer deadlock).
    - Checks `cancel_check()` at <= 0.1 s intervals and terminates the whole process group.
    - `pause_check()` does the same but keeps the files; `on_resumable(file, identity)` says, for each
      file, how to recognize it later; None when the server does not accept resuming it.
    - `resume`: files left by a pause, by name. Each is compared with the server before it is used;
      DownloadSubprocessChanged is raised when it is not the same.
    - Invalid JSON lines or unexpected subprocess exit never crash the executor unexpectedly.
    """
    eff_progress = progress_callback or on_progress
    eff_match = on_match
    eff_before = before_download_callback
    eff_logger = logger or on_log

    if cancel_check and cancel_check():
        raise DownloadSubprocessCancelled("Download cancelado pelo usuario")

    cookies_path = ydl_opts.get("cookiefile")
    # Strip any non-JSON-serializable hooks before sending across process boundary
    clean_opts = {
        k: v
        for k, v in (ydl_opts or {}).items()
        if k not in ("progress_hooks", "postprocessor_hooks", "match_filter", "logger")
    }

    req_payload = {
        "op": op,
        "url": url,
        "ydl_opts": clean_opts,
        "download": bool(download),
        "retry_without_cookies": bool(retry_without_cookies),
        "check_resume": on_resumable is not None,
        "resume": resume or {},
    }

    cmd = [sys.executable, "-B", "-m", "core.download_process"]
    # Use process_group=0 on POSIX (same session, new process group pgid=proc.pid)
    # so ffmpeg can join the exact same process group via process_group=proc.pid without EPERM.
    pg_kwargs = {"process_group": 0} if os.name != "nt" else new_process_group_kwargs()
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT),
        env=_build_subprocess_env(),
        **pg_kwargs,
    )

    if not register_child(proc, record_in_db=record_in_db):
        raise DownloadSubprocessCancelled("Download cancelado durante encerramento")

    out_queue: queue.Queue = queue.Queue()
    stderr_lines: List[str] = []

    def _read_stdout():
        try:
            assert proc.stdout is not None
            for raw in iter(proc.stdout.readline, b""):
                out_queue.put(("stdout", raw.decode("utf-8", errors="replace")))
        except Exception:
            pass
        finally:
            out_queue.put(("eof", None))

    def _read_stderr():
        try:
            assert proc.stderr is not None
            for raw in iter(proc.stderr.readline, b""):
                line = sanitize_cookies_text(raw.decode("utf-8", errors="replace").rstrip(), cookies_path)
                if line and len(stderr_lines) < 50:
                    stderr_lines.append(line)
        except Exception:
            pass

    t_out = threading.Thread(target=_read_stdout, name="ytdlp-stdout-reader", daemon=True)
    t_err = threading.Thread(target=_read_stderr, name="ytdlp-stderr-reader", daemon=True)
    t_out.start()
    t_err.start()

    try:
        assert proc.stdin is not None
        encoded = (json.dumps(req_payload, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        proc.stdin.write(encoded)
        proc.stdin.flush()
    except Exception as exc:
        stop_child(proc, timeout=3.0)
        unregister_child(proc)
        raise DownloadSubprocessError(
            sanitize_cookies_text(f"Falha ao enviar comando ao subprocesso yt-dlp: {exc}", cookies_path),
            stage="download",
        ) from exc

    deadline = (time.monotonic() + float(timeout_seconds)) if timeout_seconds is not None else None
    result_info = None
    got_result = False
    error_event: Optional[Dict[str, Any]] = None
    stdout_eof = False

    try:
        while not stdout_eof:
            if cancel_check and cancel_check():
                stop_child(proc, timeout=10.0)
                raise DownloadSubprocessCancelled("Download cancelado pelo usuario")
            if pause_check and pause_check():
                stop_child(proc, timeout=10.0)
                raise DownloadSubprocessPaused("Download pausado")
            if deadline is not None and time.monotonic() >= deadline:
                stop_child(proc, timeout=5.0)
                raise DownloadSubprocessError(
                    f"Tempo limite excedido na operação yt-dlp ({timeout_seconds:.0f}s).",
                    stage="download",
                )

            try:
                kind, payload = out_queue.get(timeout=0.1)
            except queue.Empty:
                if proc.poll() is not None and not t_out.is_alive():
                    break
                continue

            if kind == "eof":
                stdout_eof = True
                break

            line = (payload or "").strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                # Ignore malformed/unexpected non-JSON lines without crashing executor
                if eff_logger:
                    eff_logger(sanitize_cookies_text(line[:300], cookies_path))
                continue
            if not isinstance(evt, dict):
                continue

            etype = evt.get("type")
            if etype == "progress" and eff_progress is not None:
                data = evt.get("data")
                if isinstance(data, dict):
                    try:
                        eff_progress(data)
                    except Exception:
                        # A cancel raised inside progress_callback stops the subprocess
                        if cancel_check and cancel_check():
                            stop_child(proc, timeout=10.0)
                            raise DownloadSubprocessCancelled("Download cancelado pelo usuario")
                        raise
            elif etype == "resumable" and on_resumable is not None:
                on_resumable(str(evt.get("filename") or ""), evt.get("value"))
            elif etype == "changed":
                stop_child(proc, timeout=10.0)
                raise DownloadSubprocessChanged(str(evt.get("filename") or ""))
            elif etype == "before_download":
                vid = evt.get("video_id")
                if eff_match is not None:
                    eff_match({"id": vid, "ext": evt.get("ext"), "incomplete": evt.get("incomplete", False)})
                if vid and eff_before is not None:
                    eff_before(str(vid))
            elif etype == "log" and eff_logger is not None:
                msg = evt.get("message")
                if msg:
                    eff_logger(sanitize_cookies_text(str(msg), cookies_path))
            elif etype == "result":
                result_info = evt.get("info")
                got_result = True
            elif etype == "error":
                error_event = evt

        # Close stdin so child watcher exits cleanly if still waiting
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            stop_child(proc, timeout=5.0)
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)

        if cancel_check and cancel_check():
            raise DownloadSubprocessCancelled("Download cancelado pelo usuario")

        if error_event is not None:
            raise DownloadSubprocessError(
                sanitize_cookies_text(str(error_event.get("message") or "Erro no yt-dlp"), cookies_path),
                stage=str(error_event.get("stage") or "download"),
                is_postprocessing=bool(error_event.get("is_postprocessing", False)),
                is_download_error=bool(error_event.get("is_download_error", True)),
            )

        if got_result:
            return result_info

        # Subprocess died unexpectedly without emitting a result or error event
        rc = proc.returncode
        tail = " | ".join(stderr_lines[-3:]) if stderr_lines else ""
        msg = f"Subprocesso yt-dlp encerrou inesperadamente (código {rc})"
        if tail:
            msg = f"{msg}: {tail}"
        raise DownloadSubprocessError(sanitize_cookies_text(msg, cookies_path), stage="download")
    finally:
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            stop_child(proc, timeout=5.0)
        unregister_child(proc)


def start_streaming_ytdlp_subprocess(
    url: str,
    ydl_opts: Dict[str, Any],
    *,
    record_in_db: bool = True,
) -> Optional[subprocess.Popen]:
    """Start a yt-dlp streaming subprocess writing media bytes to stdout, in its own process group.

    Never passes cookies on argv (transmitted via stdin JSON).
    Returns the Popen object (already registered via register_child), or None if shutdown rejected it.
    """
    clean_opts = {
        k: v
        for k, v in (ydl_opts or {}).items()
        if k not in ("progress_hooks", "postprocessor_hooks", "match_filter", "logger")
    }
    req_payload = {"op": "stream", "url": url, "ydl_opts": clean_opts}
    cmd = [sys.executable, "-B", "-m", "core.download_process"]
    # Use process_group=0 on POSIX (same session, new process group pgid=proc.pid)
    # so ffmpeg can join the exact same process group via process_group=proc.pid without EPERM.
    pg_kwargs = {"process_group": 0} if os.name != "nt" else new_process_group_kwargs()
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT),
        env=_build_subprocess_env(),
        **pg_kwargs,
    )
    if not register_child(proc, record_in_db=record_in_db):
        return None
    try:
        assert proc.stdin is not None
        proc.stdin.write((json.dumps(req_payload, ensure_ascii=False, default=str) + "\n").encode("utf-8"))
        proc.stdin.flush()
    except Exception:
        stop_child(proc, timeout=3.0)
        unregister_child(proc)
        raise
    return proc


if __name__ == "__main__":
    raise SystemExit(_child_main())
