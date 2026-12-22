"""Classify and expand media URLs (YouTube + multi-site via yt-dlp).

Rules (YT-PLAYLIST-001 — YouTube):
- ``/playlist?list=`` → expand all entries to watch URLs
- ``/watch?v=ID&list=`` → by default keep **only** that video (list is context)
  unless ``expand_watch_list=True``
- bare ``/watch?v=ID`` or youtu.be/ID → single video
- Per-item download still uses yt-dlp ``noplaylist`` so each job is one video

Rules (YT-MULTISITE-002 — non-YouTube HTTP):
- Probe with yt-dlp flat extract; if multiple ``entries`` → N individual URLs
- Single video / no entries / extract failure → keep original URL
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

UrlItem = Union[str, Tuple[Any, ...], List[Any]]

_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
    }
)


def _log(logger: Optional[Callable[[str], None]], message: str) -> None:
    if logger:
        logger(message)


def is_http_url(url: str) -> bool:
    try:
        scheme = (urlparse((url or "").strip()).scheme or "").lower()
    except Exception:
        return False
    return scheme in {"http", "https"}


def is_youtube_url(url: str) -> bool:
    try:
        host = (urlparse(url.strip()).netloc or "").lower()
    except Exception:
        return False
    if host.startswith("www."):
        host = host[4:]
    return host in {h.replace("www.", "") for h in _YOUTUBE_HOSTS} or host in _YOUTUBE_HOSTS


def classify_youtube_url(url: str) -> str:
    """Return one of: single_video | playlist | video_with_playlist_context | other."""
    raw = (url or "").strip()
    if not raw:
        return "other"
    try:
        parsed = urlparse(raw)
    except Exception:
        return "other"

    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path or ""
    qs = parse_qs(parsed.query)

    if host not in ("youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"):
        return "other"

    if host == "youtu.be":
        vid = path.strip("/").split("/")[0] if path.strip("/") else ""
        if not vid:
            return "other"
        if "list" in qs:
            return "video_with_playlist_context"
        return "single_video"

    if "/playlist" in path:
        return "playlist"

    if path.startswith("/watch"):
        if "v" in qs and qs["v"]:
            if "list" in qs and qs["list"]:
                return "video_with_playlist_context"
            return "single_video"
        # watch without v but with list → treat as playlist page edge case
        if "list" in qs and qs["list"]:
            return "playlist"
        return "other"

    if path.startswith("/shorts/"):
        return "single_video"

    if path.startswith("/embed/"):
        return "single_video"

    return "other"


def canonicalize_watch_url(url: str) -> str:
    """Return a clean watch?v=ID URL when possible; strip list= and extra params."""
    raw = (url or "").strip()
    try:
        parsed = urlparse(raw)
    except Exception:
        return raw

    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path or ""
    qs = parse_qs(parsed.query)

    video_id = None
    if host == "youtu.be":
        video_id = path.strip("/").split("/")[0] if path.strip("/") else None
    elif path.startswith("/watch") and qs.get("v"):
        video_id = qs["v"][0]
    elif path.startswith("/shorts/"):
        video_id = path.strip("/").split("/")[1] if "/" in path.strip("/") else path.split("/")[-1]
    elif path.startswith("/embed/"):
        video_id = path.strip("/").split("/")[1] if path.count("/") >= 2 else None

    if not video_id:
        return raw

    return f"https://www.youtube.com/watch?v={video_id}"


def playlist_page_url(url: str) -> str:
    """If URL has list=, build canonical playlist URL for expansion."""
    try:
        parsed = urlparse(url.strip())
        qs = parse_qs(parsed.query)
        list_id = (qs.get("list") or [None])[0]
        if list_id:
            return f"https://www.youtube.com/playlist?list={list_id}"
    except Exception:
        pass
    return url.strip()


def _extract_entry_metadata(entry: Any, url: str, *, source_site: Optional[str] = None, index: Optional[int] = None) -> Dict[str, Any]:
    """Extract available metadata dict from a yt-dlp flat playlist entry."""
    meta: Dict[str, Any] = {"url": url}
    if index is not None:
        meta["playlist_index"] = index
    if source_site:
        meta["source_site"] = source_site
    if not isinstance(entry, dict):
        return meta
    if entry.get("id"):
        meta["video_id"] = str(entry["id"])
    if entry.get("title"):
        meta["title"] = str(entry["title"])
    channel = entry.get("channel") or entry.get("uploader") or entry.get("playlist_uploader")
    if channel:
        meta["channel"] = str(channel)
    if entry.get("duration") is not None:
        try:
            meta["duration"] = float(entry["duration"])
        except (TypeError, ValueError):
            pass
    thumb = entry.get("thumbnail")
    if not thumb and isinstance(entry.get("thumbnails"), list) and entry["thumbnails"]:
        first_t = entry["thumbnails"][0]
        if isinstance(first_t, dict):
            thumb = first_t.get("url")
    if thumb:
        meta["thumbnail_url"] = str(thumb)
    return meta


_UNAVAILABLE_TITLES = {
    "[private video]": "privado",
    "[deleted video]": "excluído",
    "[unavailable video]": "indisponível",
}


def _unavailable_reason(entry: Any) -> Optional[str]:
    """Why a playlist entry cannot be downloaded now, or None."""
    if not isinstance(entry, dict):
        return None
    if entry.get("live_status") == "is_upcoming":
        return "ainda não estreou"
    return _UNAVAILABLE_TITLES.get(str(entry.get("title") or "").strip().lower())


def _collect_entries(
    info: Dict[str, Any],
    address: Callable[[Any], Optional[str]],
    *,
    source_site: Optional[str] = None,
    details: bool = False,
) -> List[Dict[str, Any]]:
    """Entries in order. Repeated ones are dropped or, with ``details``, kept and marked."""
    out: List[Dict[str, Any]] = []
    seen = set()
    for entry in info.get("entries") or ():
        url = address(entry) if entry else None
        if not url or (url in seen and not details):
            continue
        meta = _extract_entry_metadata(entry, url, source_site=source_site, index=len(out) + 1)
        if details:
            meta["duplicate"] = url in seen
            meta["unavailable"] = _unavailable_reason(entry)
            meta["playlist_title"] = info.get("title")
        seen.add(url)
        out.append(meta)
    return out


def _youtube_entry_url(entry: Any) -> Optional[str]:
    if entry.get("url") and str(entry["url"]).startswith("http"):
        u = str(entry["url"])
        if "watch" in u or "youtu.be" in u:
            return canonicalize_watch_url(u)
    if entry.get("id"):
        return f"https://www.youtube.com/watch?v={entry['id']}"
    if entry.get("webpage_url"):
        return canonicalize_watch_url(str(entry["webpage_url"]))
    return None


def video_metadata(
    url: str,
    *,
    cookies_path: Optional[str] = None,
    ydl_factory: Optional[Callable[..., Any]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    timeout_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Metadata of one YouTube video, without downloading it. Raises when it is not available."""
    from core.download_process import apply_cookies, run_ytdlp_subprocess, sanitize_cookies_text

    watch = canonicalize_watch_url(url)
    ydl_opts: dict[str, Any] = {"skip_download": True, "quiet": True, "no_warnings": True, "noplaylist": True}
    apply_cookies(ydl_opts, cookies_path)
    try:
        if ydl_factory is not None:
            with ydl_factory(ydl_opts) as ydl:
                info = ydl.extract_info(watch, download=False)
        else:
            info = run_ytdlp_subprocess(
                "extract_info", watch, ydl_opts,
                cancel_check=cancel_check, timeout_seconds=timeout_seconds, download=False, record_in_db=True,
            )
    except Exception as exc:
        raise RuntimeError(sanitize_cookies_text(str(exc), cookies_path)) from None
    if not info:
        raise RuntimeError("Sem informações sobre o vídeo")
    return _extract_entry_metadata(info, watch, source_site="youtube")


def expand_playlist_entries_with_metadata(
    url: str,
    *,
    cookies_path: Optional[str] = None,
    logger: Optional[Callable[[str], None]] = None,
    ydl_factory: Optional[Callable[..., Any]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    timeout_seconds: Optional[float] = None,
    details: bool = False,
) -> List[Dict[str, Any]]:
    """Expand a playlist URL into ordered item metadata dicts via yt-dlp flat extract (subprocess)."""
    from core.download_process import (
        DownloadSubprocessCancelled,
        apply_cookies,
        run_ytdlp_subprocess,
        sanitize_cookies_text,
    )

    if cancel_check and cancel_check():
        return []

    ydl_opts: dict[str, Any] = {
        "extract_flat": "in_playlist",
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": False,
    }
    apply_cookies(ydl_opts, cookies_path)

    try:
        if ydl_factory is not None:
            with ydl_factory(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
        else:
            info = run_ytdlp_subprocess(
                "extract_info",
                url,
                ydl_opts,
                cancel_check=cancel_check,
                timeout_seconds=timeout_seconds,
                download=False,
                record_in_db=True,
            )
    except DownloadSubprocessCancelled:
        return []
    except Exception as exc:
        _log(logger, f"❌ Falha ao expandir playlist: {sanitize_cookies_text(str(exc), cookies_path)}")
        return []

    if not info:
        return []

    entries = info.get("entries")
    if entries is None:
        vid = info.get("id")
        if vid:
            watch = f"https://www.youtube.com/watch?v={vid}"
            return [_extract_entry_metadata(info, watch, source_site="youtube", index=1)]
        webpage = info.get("webpage_url") or info.get("original_url") or url
        return [_extract_entry_metadata(info, str(webpage), source_site="youtube", index=1)]

    out = _collect_entries(info, _youtube_entry_url, source_site="youtube", details=details)
    _log(logger, f"📋 Playlist expandida: {len(out)} vídeo(s)")
    return out


def expand_playlist_entries(
    url: str,
    *,
    cookies_path: Optional[str] = None,
    logger: Optional[Callable[[str], None]] = None,
    ydl_factory: Optional[Callable[..., Any]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    timeout_seconds: Optional[float] = None,
) -> List[str]:
    """Expand a playlist URL into watch?v= URLs via yt-dlp flat extract.

    ``ydl_factory`` is injectable for tests: callable returning a context manager
    with ``extract_info(url, download=False)``.
    """
    items = expand_playlist_entries_with_metadata(
        url,
        cookies_path=cookies_path,
        logger=logger,
        ydl_factory=ydl_factory,
        cancel_check=cancel_check,
        timeout_seconds=timeout_seconds,
    )
    return [item["url"] for item in items]


def _generic_entry_url(entry: Any) -> Optional[str]:
    """Best-effort absolute URL for a yt-dlp flat playlist entry (any site)."""
    if not entry or not isinstance(entry, dict):
        return None
    for key in ("webpage_url", "original_url", "url"):
        raw = entry.get(key)
        if not raw:
            continue
        u = str(raw).strip()
        if u.startswith("http://") or u.startswith("https://"):
            return u
    return None


def expand_generic_entries_with_metadata(
    url: str,
    *,
    cookies_path: Optional[str] = None,
    logger: Optional[Callable[[str], None]] = None,
    ydl_factory: Optional[Callable[..., Any]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    timeout_seconds: Optional[float] = None,
    details: bool = False,
) -> List[Dict[str, Any]]:
    """Expand non-YouTube playlist/set/album into ordered metadata dicts (subprocess)."""
    raw = (url or "").strip()
    if not raw or not is_http_url(raw):
        return [{"url": raw}] if raw else []
    if cancel_check and cancel_check():
        return []

    from core.download_process import (
        DownloadSubprocessCancelled,
        apply_cookies,
        run_ytdlp_subprocess,
        sanitize_cookies_text,
    )

    ydl_opts: dict[str, Any] = {
        "extract_flat": "in_playlist",
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": False,
    }
    apply_cookies(ydl_opts, cookies_path)

    try:
        if ydl_factory is not None:
            with ydl_factory(ydl_opts) as ydl:
                info = ydl.extract_info(raw, download=False)
        else:
            info = run_ytdlp_subprocess(
                "extract_info",
                raw,
                ydl_opts,
                cancel_check=cancel_check,
                timeout_seconds=timeout_seconds,
                download=False,
                record_in_db=True,
            )
    except DownloadSubprocessCancelled:
        return []
    except Exception as exc:
        _log(
            logger,
            f"⚠️ Multi-site: falha ao inspecionar URL (mantendo original): "
            f"{sanitize_cookies_text(str(exc), cookies_path)}",
        )
        return [{"url": raw}]

    if not info:
        return [{"url": raw}]

    entries = info.get("entries")
    if entries is None:
        return [_extract_entry_metadata(info, raw)]

    out = _collect_entries(info, _generic_entry_url, details=details)
    if len(out) <= 1:
        return [_extract_entry_metadata(info, raw)]

    _log(logger, f"📋 Playlist/set multi-site expandido: {len(out)} item(ns)")
    return out


def expand_generic_entries(
    url: str,
    *,
    cookies_path: Optional[str] = None,
    logger: Optional[Callable[[str], None]] = None,
    ydl_factory: Optional[Callable[..., Any]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    timeout_seconds: Optional[float] = None,
) -> List[str]:
    """Expand non-YouTube playlist/set/album via yt-dlp flat extract.

    - Multiple entries → list of absolute entry URLs
    - Single / no entries / extract failure → ``[original_url]`` (stable, no crash)

    ``ydl_factory`` is injectable for tests (same contract as expand_playlist_entries).
    """
    items = expand_generic_entries_with_metadata(
        url,
        cookies_path=cookies_path,
        logger=logger,
        ydl_factory=ydl_factory,
        cancel_check=cancel_check,
        timeout_seconds=timeout_seconds,
    )
    return [item["url"] for item in items]


def _unpack_item(item: UrlItem) -> Tuple[Any, str, Any]:
    if isinstance(item, (tuple, list)):
        queue_id = item[0] if len(item) >= 1 else None
        url = str(item[1]) if len(item) >= 2 else ""
        item_type = item[2] if len(item) >= 3 else None
        return queue_id, url, item_type
    return None, str(item), None


def _pack_item(queue_id: Any, url: str, item_type: Any, *, as_tuple: bool) -> UrlItem:
    if as_tuple:
        return (queue_id, url, item_type)
    return url


def expand_input_urls(
    items: Sequence[UrlItem],
    *,
    expand_watch_list: bool = False,
    cookies_path: Optional[str] = None,
    logger: Optional[Callable[[str], None]] = None,
    ydl_factory: Optional[Callable[..., Any]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    timeout_seconds: Optional[float] = None,
) -> List[UrlItem]:
    """Expand mixed inputs into a flat list of processable URLs / queue tuples.

    - Playlist page → N watch URLs (queue_id cleared for expanded children)
    - watch?v=&list= → 1 canonical watch URL unless expand_watch_list
    - single video → 1 canonical watch URL
    - local / other → unchanged
    """
    result: List[UrlItem] = []

    for item in items:
        if cancel_check and cancel_check():
            break
        as_tuple = isinstance(item, (tuple, list))
        queue_id, url, item_type = _unpack_item(item)
        url = (url or "").strip()
        if not url:
            continue

        # Local files: pass through
        if item_type == "local":
            result.append(_pack_item(queue_id, url, item_type, as_tuple=as_tuple))
            continue
        if Path(url).expanduser().exists() and not url.startswith("http"):
            result.append(_pack_item(queue_id, url, item_type or "local", as_tuple=as_tuple))
            continue

        # Non-YouTube HTTP: optional generic playlist/set expansion (YT-MULTISITE-002)
        if not is_youtube_url(url):
            if is_http_url(url):
                entries = expand_generic_entries(
                    url,
                    cookies_path=cookies_path,
                    logger=logger,
                    ydl_factory=ydl_factory,
                    cancel_check=cancel_check,
                    timeout_seconds=timeout_seconds,
                )
                if cancel_check and cancel_check():
                    break
                for i, entry_url in enumerate(entries):
                    qid = queue_id if i == 0 else None
                    result.append(_pack_item(qid, entry_url, item_type, as_tuple=as_tuple))
            else:
                result.append(_pack_item(queue_id, url, item_type, as_tuple=as_tuple))
            continue

        kind = classify_youtube_url(url)

        if kind == "playlist":
            entries = expand_playlist_entries(
                url,
                cookies_path=cookies_path,
                logger=logger,
                ydl_factory=ydl_factory,
                cancel_check=cancel_check,
                timeout_seconds=timeout_seconds,
            )
            if cancel_check and cancel_check():
                break
            if not entries:
                _log(logger, "⚠️ Playlist sem entradas; mantendo URL original")
                result.append(_pack_item(queue_id, url, item_type, as_tuple=as_tuple))
                continue
            for i, watch in enumerate(entries):
                # Only first expanded item keeps original queue_id for status mapping
                qid = queue_id if i == 0 else None
                result.append(_pack_item(qid, watch, item_type, as_tuple=as_tuple))
            continue

        if kind == "video_with_playlist_context":
            if expand_watch_list:
                pl = playlist_page_url(url)
                entries = expand_playlist_entries(
                    pl,
                    cookies_path=cookies_path,
                    logger=logger,
                    ydl_factory=ydl_factory,
                    cancel_check=cancel_check,
                    timeout_seconds=timeout_seconds,
                )
                if cancel_check and cancel_check():
                    break
                if entries:
                    for i, watch in enumerate(entries):
                        qid = queue_id if i == 0 else None
                        result.append(_pack_item(qid, watch, item_type, as_tuple=as_tuple))
                    continue
            # Default: only the video itself
            watch = canonicalize_watch_url(url)
            _log(logger, f"🎬 Vídeo com list= (contexto): processando só {watch}")
            result.append(_pack_item(queue_id, watch, item_type, as_tuple=as_tuple))
            continue

        if kind == "single_video":
            watch = canonicalize_watch_url(url)
            result.append(_pack_item(queue_id, watch, item_type, as_tuple=as_tuple))
            continue

        result.append(_pack_item(queue_id, url, item_type, as_tuple=as_tuple))

    return result


def count_expanded_videos(items: Sequence[UrlItem]) -> int:
    """Count resulting video-like URLs after expand (for UI messages)."""
    n = 0
    for item in items:
        _, url, item_type = _unpack_item(item)
        if item_type == "local":
            continue
        if is_youtube_url(url) or (url.startswith("http") and "youtu" in url):
            n += 1
        elif url.startswith("http"):
            n += 1
    return n
