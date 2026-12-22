"""Cover images of the videos: disk cache, remote thumbnail, then a frame of the local video.

Everything here may wait for the disk, the network or FFmpeg. Never call it from the GUI thread.
"""

from __future__ import annotations

from collections import namedtuple
import hashlib
import http.client
import io
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Optional
import urllib.error
import urllib.request

from PIL import Image

from config import Config
from database import _connect, ensure_database_ready, from_storage_path

SIZE = (480, 270)  # twice the smallest card, in 16:9
DISK_LIMIT = 256 * 1024 * 1024
DOWNLOAD_LIMIT = 5 * 1024 * 1024
PIXEL_LIMIT = 40_000_000
NETWORK_TIMEOUT = 8
FRAME_TIMEOUT = 20
OFFLINE_PAUSE = 60  # without network, one attempt per minute is enough
RETRY_AFTER = 600

# key: identifies the source of the image; "" when there is none now.
# data: the JPEG, or None when `known` is still right or there is no image.
Cover = namedtuple("Cover", "key data")
NO_COVER = Cover("", None)

_YOUTUBE = re.compile(r"^https://i\.ytimg\.com/vi(?:_webp)?/([\w-]{11})/")
_lock = threading.Lock()
_blocked: Dict[str, float] = {}  # source -> when it may be tried again
_offline_until = 0.0
_total: Optional[int] = None  # bytes in the cache folder, known after the first write


class _Stopped(Exception):
    pass


class _Offline(Exception):
    """No network now. Says nothing about the image, which may be tried again soon."""


def cache_dir() -> Path:
    return Path(Config().thumbnails_dir) / "covers"


def load(
    video_id: int,
    *,
    known: str = "",
    stopped: Callable[[], bool] = lambda: False,
) -> Cover:
    """The cover of a video. With `known` still right, answers without reading the image."""
    ensure_database_ready()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT thumbnail_url, video_path, duration FROM videos WHERE id = ?", (int(video_id),)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return NO_COVER
    url, path, duration = (row[0] or "").strip(), from_storage_path(row[1]), row[2]
    try:
        if url.lower().startswith(("http://", "https://")):
            key = _key("remote", url)
            cover = _cached(key, known) or _create(key, lambda: _download(url, stopped), stopped)
            if cover:
                return cover
        state = _file_state(path)
        if state:
            key = _key("frame", *state)
            cover = _cached(key, known)
            # A job may have started while the remote thumbnail was being fetched.
            if not cover and not stopped() and not _job_running():
                cover = _create(key, lambda: _frame(path, duration, stopped), stopped)
            if cover:
                return cover
    except _Stopped:
        pass
    return NO_COVER


def _job_running() -> bool:
    conn = _connect()
    try:
        return conn.execute("SELECT 1 FROM jobs WHERE status = 'running' LIMIT 1").fetchone() is not None
    finally:
        conn.close()


def _key(*source: Any) -> str:
    return hashlib.sha256("\0".join(map(str, source)).encode()).hexdigest()[:40]


def _file_state(path: Optional[str]) -> Optional[tuple]:
    try:
        info = os.stat(path) if path else None
    except (OSError, ValueError):
        return None
    return (path, info.st_mtime_ns, info.st_size) if info else None


# --- Disk cache ---


def _cached(key: str, known: str) -> Optional[Cover]:
    path = cache_dir() / f"{key}.jpg"
    try:
        if key == known:
            os.utime(path)
            return Cover(key, None)
        data = path.read_bytes()
        if data[:2] != b"\xff\xd8" or data[-2:] != b"\xff\xd9":
            path.unlink()
            return None
        os.utime(path)  # the oldest one leaves first
        return Cover(key, data)
    except OSError:
        return None


def _create(key: str, make: Callable[[], Optional[bytes]], stopped: Callable[[], bool]) -> Optional[Cover]:
    with _lock:
        if time.monotonic() < _blocked.get(key, 0):
            return None
    try:
        raw = make()
    except _Offline:
        return None
    if stopped():
        raise _Stopped
    data = _shrink(raw) if raw else None
    if data is None:
        with _lock:
            _blocked[key] = time.monotonic() + RETRY_AFTER
        return None
    _store(key, data)
    return Cover(key, data)


def _shrink(raw: bytes) -> Optional[bytes]:
    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.width * image.height > PIXEL_LIMIT or min(image.size) < 2:
                return None
            image.draft("RGB", SIZE)
            image = image.convert("RGB")
            # Cover the card without enlarging a small image.
            scale = min(1, max(SIZE[0] / image.width, SIZE[1] / image.height))
            image = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))))
            left, top = max(0, (image.width - SIZE[0]) // 2), max(0, (image.height - SIZE[1]) // 2)
            image = image.crop((left, top, min(image.width, left + SIZE[0]), min(image.height, top + SIZE[1])))
            out = io.BytesIO()
            image.save(out, "JPEG", quality=85)
            return out.getvalue()
    except Exception:  # Pillow raises many kinds of error for a broken image
        return None


def _store(key: str, data: bytes) -> None:
    """Best effort: without space or permission the image is still shown."""
    global _total
    folder = cache_dir()
    temporary = None
    try:
        folder.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(suffix=".tmp", dir=folder)
        with os.fdopen(handle, "wb") as file:
            file.write(data)
        os.replace(temporary, folder / f"{key}.jpg")
    except OSError:
        if temporary:
            Path(temporary).unlink(missing_ok=True)
        return
    with _lock:
        if _total is not None:
            _total += len(data)
        if _total is None or _total > DISK_LIMIT:
            _total = _prune(folder)


def _prune(folder: Path) -> int:
    """Measure the folder and, above the limit, remove the covers used longest ago."""
    files, total = [], 0
    for entry in os.scandir(folder):
        try:
            info = entry.stat()
            if entry.name.endswith(".tmp"):
                if time.time() - info.st_mtime > 3600:  # left by an interrupted write
                    os.unlink(entry.path)
            elif entry.name.endswith(".jpg"):
                files.append((info.st_mtime, info.st_size, entry.path))
                total += info.st_size
        except OSError:
            continue
    if total > DISK_LIMIT:
        for _, size, path in sorted(files):
            if total <= DISK_LIMIT * 9 // 10:
                break
            try:
                os.unlink(path)
            except OSError:
                continue
            total -= size
    return total


# --- Sources ---


def _download(url: str, stopped: Callable[[], bool]) -> Optional[bytes]:
    global _offline_until
    if time.monotonic() < _offline_until:
        raise _Offline
    addresses = [url]
    youtube = _YOUTUBE.match(url)
    if youtube:  # the large image does not exist for every video
        addresses.append(f"https://i.ytimg.com/vi/{youtube[1]}/mqdefault.jpg")
    for address in addresses:
        try:
            return _interruptible(lambda: _get(address), stopped)
        except urllib.error.HTTPError as exc:
            if exc.code not in (404, 410):
                return None
        except (ValueError, http.client.HTTPException):  # bad address or broken answer
            return None
        except OSError as exc:  # no route, no name, timeout
            _offline_until = time.monotonic() + OFFLINE_PAUSE
            raise _Offline from exc
    return None


def _get(url: str) -> Optional[bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=NETWORK_TIMEOUT) as response:
        data = response.read(DOWNLOAD_LIMIT + 1)
    return data if len(data) <= DOWNLOAD_LIMIT else None


def _interruptible(call: Callable[[], Any], stopped: Callable[[], bool]) -> Any:
    """A connection cannot be aborted. When stopped, its answer is ignored instead of waited for."""
    outcome: Dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["value"] = call()
        except BaseException as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=run, name="cover-download", daemon=True)
    thread.start()
    while thread.is_alive():
        if stopped():
            raise _Stopped
        thread.join(0.05)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def _frame(path: str, duration: Any, stopped: Callable[[], bool]) -> Optional[bytes]:
    from core.media_converter import MediaConversionError, find_ffmpeg

    try:
        moment = min(10.0, float(duration or 0) / 10)
        command = [
            find_ffmpeg(), "-nostdin", "-v", "error", "-ss", f"{moment:.2f}", "-i", path,
            "-map", "0:v:0", "-frames:v", "1", "-vf", f"scale={SIZE[0]}:-2",
            "-f", "image2pipe", "-c:v", "mjpeg", "-",
        ]
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (MediaConversionError, OSError, ValueError):
        return None
    deadline = time.monotonic() + FRAME_TIMEOUT
    while True:
        try:
            return process.communicate(timeout=0.05)[0] or None
        except subprocess.TimeoutExpired:
            if stopped() or time.monotonic() > deadline:
                process.kill()
                process.communicate()
                if stopped():
                    raise _Stopped
                return None
