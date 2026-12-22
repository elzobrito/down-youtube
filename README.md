# YouTube Transcriber (down-youtube)

ASCII logo (raster of [`assets/icon.svg`](assets/icon.svg): disc + play/download, waveform, transcript lines, AI spark):

```text
    ╭────────────────────────────────────╮
    │                              ✦     │
    │      ╭──────────────╮   ▐▌  ▐█     │
    │    ╱                  ╲  ▐█  ██▌   │
    │   │     ▶ · · · ·     │  ██▌ ███▌  │
    │   │     ▶   │         │  ███▌███   │
    │   │     ▶   ▼         │  ▐█  ▐▌    │
    │    ╲     ╲ ╱  ╱      ╱   ───────── │
    │      ╰─────╳─────╯      ────────   │
    │                        ──────      │
    ╰────────────────────────────────────╯
         YouTube Transcriber · down-youtube
```

Local-first tool for downloading, transcribing, organizing, and exporting media.
**YouTube** is first-class; other sites (e.g. Vimeo, X/Twitter) work **best-effort**
via `yt-dlp`. Local files are supported. Stack: PySide6 (Qt), `yt-dlp`, FFmpeg,
`whisper.cpp`, SQLite, optional Ollama + [rag-sqlite](https://github.com/elzobrito/rag-sqlite).

Window / desktop icon: [`assets/icon.svg`](assets/icon.svg) (+ PNG exports).

![Python](https://img.shields.io/badge/Python-3.10+-blue.svg)
![License](https://img.shields.io/badge/License-MIT-green.svg)
![Platform](https://img.shields.io/badge/Platform-Linux-lightgrey.svg)

![Biblioteca: transcriptions as cards with cover, duration, language and text source](docs/images/library.png)

![Reader: video cover, choice between Whisper and YouTube captions, and the transcription](docs/images/reader.png)

The interface is in Portuguese. The videos shown are made-up examples.

In one line:

```text
URL (video or playlist) or media file
  -> Expand playlist if needed
  -> Reuse published captions, or download/convert
  -> Transcribe (chunk long audio)
  -> Review / export / chat / long-term memory
```

## Architecture (GUI + CLI + API)

All three interfaces share one application layer and one SQLite database:

```text
┌─────────────┐  ┌─────────────┐  ┌──────────────────┐
│  GUI (Qt)   │  │  CLI        │  │  API HTTP        │
│  desktop    │  │  scripts    │  │  FastAPI         │
└──────┬──────┘  └──────┬──────┘  └────────┬─────────┘
       │                │                  │
       └────────────────┼──────────────────┘
                        ▼
              ┌─────────────────────┐
              │  app/               │  jobs queue, library facade
              │  (application layer)│
              └──────────┬──────────┘
                         ▼
              ┌─────────────────────┐
              │  core/ + database   │  worker, yt-dlp, whisper, SQLite
              └─────────────────────┘
```

| Interface | Entry | Notes |
| --- | --- | --- |
| **Desktop GUI** | `python main.py` | PySide6; uses the same queue as CLI/API |
| **Previous GUI** | `python main.py --antiga` | Tkinter, same data; also opens by itself when PySide6 is not installed |
| **CLI jobs** | `python -m cli jobs …` | Create / status / list / cancel |
| **HTTP API** | `python -m cli serve` | FastAPI default `http://127.0.0.1:8765` |
| **Sync CLI** | `python main.py URL…` | Creates a job and waits for completion |

### Job lifecycle

```text
draft → queued → running → done | failed | cancelled
```

- One job runs at a time, across every process that uses the same data (GUI, CLI and API).
- Cancelling reaches a job that runs in another process and ends its child programs.
- Mutations use **POST**; status uses **GET** (never trigger downloads via GET).
- Optional API auth: set `DOWN_YOUTUBE_API_TOKEN` and send `X-API-Key` or `Authorization: Bearer …`.
- Full HTTP/CLI reference: **[docs/guides/web-api.md](docs/guides/web-api.md)**.

### Playlists vs single videos (YouTube)

| URL shape | Behavior |
| --- | --- |
| `youtube.com/watch?v=ID` | One job for that video |
| `youtube.com/playlist?list=PL…` | Expanded with yt-dlp flat playlist → **N** watch URLs, processed one by one |
| `youtube.com/watch?v=ID&list=PL…` | **Default:** only that video (`list=` is context). UI can offer expanding the full playlist |
| Per-item download | Still uses yt-dlp `noplaylist` so each job is a single video |

Implementation: `core/url_resolver.py` (classify + expand); worker / Download / Queue / CLI all use the same expansion.

### Multi-site support (best-effort via yt-dlp)

YouTube remains the **primary, fully tested** path. Other HTTP(S) URLs are accepted
and handed to **yt-dlp** without YouTube-only extractor options
(`player_client`, etc.). Support quality depends on the yt-dlp extractor for that site.

| Input | Support level |
| --- | --- |
| **YouTube** (watch, Shorts, Music, playlists) | Full — expand, download, transcribe, library, LTM, quality presets |
| **Local files** (audio/video on disk) | Full — no URL required |
| **Other sites** (e.g. **Vimeo**, **X/Twitter** status URLs, SoundCloud) | **Best-effort** via yt-dlp — single URL and multi-entry sets when `entries` exist |
| **DRM / subscription video apps** (Netflix, Disney+, etc.) | **Not supported** — not a general “any video on the internet” downloader |

Notes:

- Non-YouTube downloads use generic yt-dlp format strings (and optional best-quality
  settings) **without** `extractor_args.youtube`.
- Multi-entry non-YouTube URLs are expanded via flat extract; UI confirms when N>1.
- Cookies still help on sites that require login; configure a cookies file in Settings.
- `source_site` in the library comes from yt-dlp `extractor_key` (or host fallback).
- Keep yt-dlp updated: extractors break when sites change.

## At A Glance

- Tested on Linux (Wayland and X11). The code keeps Windows paths, but the current
  desktop interface **has not been tested on Windows**.
- Downloads YouTube audio or video through `yt-dlp` (full support), plus other
  sites **best-effort** via the same engine (not DRM); cookies for restricted sessions;
  single videos and playlists/sets.
- Processes local audio/video files without requiring a URL.
- Transcribes locally through `whisper.cpp`, using CPU or GPU builds depending
  on the installed backend.
- **Long audio (>10 minutes)** is automatically split into **5-minute owned
  intervals** with 5-second overlap and silence-aware cuts, then merged with
  timestamp de-duplication (reduces prolonged Whisper hallucination loops).
- Can **use the captions published with a video** instead of transcribing, without
  downloading the media, or keep both texts and let you choose the active one.
- **Converts media** with FFmpeg: container change without re-encoding, simple and
  advanced modes, and hardware encoders that passed a real test on the machine.
- Stores history, queue, settings, transcriptions, and chat sessions in SQLite.
- Builds an optional **long-term memory** projection via
  [rag-sqlite](https://github.com/elzobrito/rag-sqlite) (`youtube_rag.sqlite` +
  `rag_corpus/`) for retrieval-augmented chat across the library.
- Exports transcripts as TXT, SRT, VTT, DOCX, PDF, and Markdown.
- Can create a local, reviewable **Phi-4 Mini** post-ASR draft while keeping
  the original transcription immutable.
- Provides an optional Ollama chat window for asking questions about completed
  transcriptions (with LTM `remember` scope: current video or full library).
- Includes a streaming pipeline that overlaps download and conversion work,
  plus traditional and keep-video modes.
- **Shared job queue** across GUI, CLI, and HTTP API (`app.jobs` + `jobs` table).
- Light and dark themes, full keyboard use, and accessible names on every control.
- SQLite backup/restore uses the Online Backup API + integrity check + SHA-256.

## Feature Inventory

Implemented user-facing capabilities:

| Area | Available functions |
| --- | --- |
| Input | YouTube URL processing (single video **or playlist**), multi-site HTTP URLs best-effort via yt-dlp (incl. X/Twitter status URLs), local audio/video files, clipboard http(s) detection, CLI/API job create |
| Jobs / API | Async job queue (`app.jobs`); CLI `python -m cli`; FastAPI `POST/GET /v1/jobs`, `GET /v1/library`, `GET /v1/health` |
| Download | `yt-dlp` audio/video download (YouTube-aware opts only on YouTube hosts), cookies, progress hooks, streaming→traditional fallback, optional best video/audio quality settings |
| Conversion | FFmpeg audio extraction, normalization, WAV conversion, media duration detection |
| Transcription | `whisper.cpp` execution, language selection, thread/beam/best-of settings, optional GPU/VAD/context hardening, duplicate detection by audio hash; **long audio (>10 min) → 5 min overlap/silence-aware chunks**, timestamp de-duplication, cancel/progress across chunks |
| Text source | Whisper, published captions first, captions only, or both for comparison; author or automatic captions, with the language of your choice |
| Queue | Add links, import `.txt` lists, reorder (buttons, keys, drag), pause the queue or an item, pause a running download, process selected/failed items, retry count and reason |
| Library | Cards or compact list with thumbnails, all items paged, search in text, title, channel and file name, language filter, text origin on every item (Whisper, author captions or automatic captions), Original/Aprimorada/Estudo, caption and Whisper side by side with the differences marked, mark as used |
| Convert media | Single files or batches, name preview, MP4, MKV, WebM, MP3, M4A, WAV and FLAC, MOV without re-encoding, resolution, frame rate, codec, bitrate, volume, tracks and subtitles, NVENC/VAAPI/QSV when they really work |
| Media access | Open saved audio or video files through the operating system |
| Export | TXT, SRT, VTT, DOCX, PDF, and Markdown export for the version displayed |
| Chat | Ollama connection check, model configuration, streamed chat responses, persistent chat sessions per transcription; LTM retrieval (`remember`) with video vs full-library scope |
| History | Every record, search, reprocessing, repeat a conversion with the same options |
| Settings | Paths, language, performance, captions, themes, notifications, Ollama models, long-term memory, backup; long-audio defaults `threshold=600s`, `chunk=300s`, `overlap=5s`, silence-aware cuts |
| Long-term memory | `core/rag_bridge.py` projects transcriptions to `rag_corpus/`, indexes via rag-sqlite CLI, manifest lookup for citations, durable index queue |
| Diagnostics | State, path and version of each component; device choice (automatic, CPU or a given GPU) with the device really used |
| Components | Download, check and remove official whisper.cpp models; look up, install and undo a `yt-dlp` update. Network is used only after a click |
| Notifications | Windows toast notifications through `winotify`; Linux desktop notifications through `notify-send` |
| Data safety | SQLite backup/restore via Online Backup API + `quick_check` + SHA-256 (**Configurações**) |
| Portability | Portable-mode helpers through `portable.flag`; `.gitignore` excludes `data/`, sqlite, corpus |

Not available: Google Drive upload, text translation, and "export all" as ZIP. The
previous interface shows these buttons, but they only display a notice.

## Quickstart

```bash
git clone https://github.com/elzobrito/down-youtube.git
cd down-youtube
python -m venv .venv
```

Activate the environment:

```bash
# Linux
source .venv/bin/activate

# Windows PowerShell
.\.venv\Scripts\Activate.ps1
```

Install dependencies and start the **desktop** app:

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python main.py
```

`python main.py --antiga` opens the previous Tkinter interface with the same data.

#### Data from versions before 4.0

Version 4.0 keeps its data in `~/.youtube_transcriber/v2`. If an older database is
found, the app stops and asks you to prepare the data first. Close every instance, then:

```bash
python -m utils.data_upgrade             # shows the plan, writes nothing
python -m utils.data_upgrade --executar  # backs up, copies, migrates and checks
```

The old database is kept unchanged and becomes read-only, so an older version cannot
write to it by mistake. Portable mode does the same inside `data/`.

### CLI (jobs)

```bash
# Enqueue (prints job_id)
python -m cli jobs create --url "https://www.youtube.com/watch?v=..."
python -m cli jobs create --url "https://x.com/user/status/1234567890"
python -m cli jobs create --path "/path/to/audio.mp3"

# Wait until finished (exit code 1 on failure)
python -m cli jobs create --url "https://..." --wait

python -m cli jobs status <job_id>
python -m cli jobs list
python -m cli jobs list --status failed
python -m cli jobs cancel <job_id>
python -m cli library list
python -m cli library list -q keyword
```

### HTTP API

```bash
# Default: 127.0.0.1:8765 (local only)
python -m cli serve

curl -s -X POST http://127.0.0.1:8765/v1/jobs \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://www.youtube.com/watch?v=..."}'

curl -s http://127.0.0.1:8765/v1/jobs/<job_id>
curl -s http://127.0.0.1:8765/v1/health
```

Optional token:

```bash
export DOWN_YOUTUBE_API_TOKEN='your-secret'
python -m cli serve
# then: -H 'X-API-Key: your-secret'
```

### Sync URL mode (still supported)

```bash
python main.py "https://www.youtube.com/watch?v=..."
python main.py --url "https://www.youtube.com/watch?v=..."
python main.py --urls urls.txt
```

When no URL is passed, the desktop interface opens. See
[docs/guides/web-api.md](docs/guides/web-api.md) for the full API surface.

## Requirements

### Python

Python 3.10 or newer is required. The current version is tested with Python 3.14.

```bash
python --version
```

### FFmpeg

FFmpeg must be installed and available on `PATH`, or configured in the app
settings.

```bash
ffmpeg -version
```

Common install paths:

| Platform | Typical setup |
| --- | --- |
| Linux | Install with the system package manager, for example `sudo apt install ffmpeg` |
| Windows | Install a Windows build and add its `bin` directory to `PATH` |

### whisper.cpp

Build or install `whisper.cpp`, then download a model:

```bash
git clone https://github.com/ggml-org/whisper.cpp
cd whisper.cpp
cmake -B build
cmake --build build --config Release
./models/download-ggml-model.sh base
```

Configure the app with the path to the `whisper-cli` binary. The model can be
downloaded, checked and selected in **Configurações → Modelos do Whisper**, or
pointed to by hand.

### Ollama

Ollama is optional and supports both Chat IA and the post-ASR improvement
workflow. The two features have independent model settings. For the default
improvement model:

```bash
ollama pull phi4-mini:latest
```

In Biblioteca, select a transcription and choose **Aprimorar com IA**. Processing
runs sequentially in background chunks and creates a draft; it never replaces
the original. Review each proposed correction/outtake, then either approve the
selection or reject the draft. Only an approved revision becomes the effective
text used by search, Chat IA, and RAG. **Voltar ao original** deactivates that
revision and schedules the original for RAG reindexing.

The study Markdown is derived deterministically from the faithful corrected
text. Commands found in speech are displayed as text only and are never
executed. Unknown lexical rewrites remain unselected until a person approves
them.

## Desktop Launcher

A Linux `.desktop` entry can point at a small wrapper on your `PATH`, for example:

```text
~/.local/bin/youtube-transcriber
```

Typical wrapper shape (machine-agnostic paths — adjust to your install):

```bash
#!/usr/bin/env bash
set -euo pipefail
# Prefer a dedicated venv, or fall back to the project checkout:
ROOT="${DOWN_YOUTUBE_ROOT:-$HOME/desenvolvimento/down-youtube}"
VENV="${DOWN_YOUTUBE_VENV:-$HOME/.local/opt/down-youtube-venv}"
if [[ -x "$VENV/bin/python" ]]; then
  exec "$VENV/bin/python" "$ROOT/main.py" "$@"
fi
if [[ -x "$ROOT/.venv/bin/python" ]]; then
  exec "$ROOT/.venv/bin/python" "$ROOT/main.py" "$@"
fi
exec python3 "$ROOT/main.py" "$@"
```

`youtube-transcriber --antiga` then opens the previous interface.

Optional env vars:

| Variable | Purpose |
| --- | --- |
| `DOWN_YOUTUBE_ROOT` | Path to the repository checkout |
| `DOWN_YOUTUBE_VENV` | Path to the Python virtualenv used by the launcher |

Icon assets live under `assets/` (`icon.svg`, `icon.png`). A sample desktop file is
`assets/youtube-transcriber.desktop` — copy it to `~/.local/share/applications/`
and set `Exec=` / `Icon=` to paths that exist on **your** machine.

If the launcher does not open, check that `Exec` points to an existing script and
that the venv (or system) Python can import the project dependencies.

## Dependencies

| Package | Purpose |
| --- | --- |
| `yt-dlp` | Download and metadata extraction (YouTube + multi-site extractors) |
| `PySide6-Essentials` | Desktop interface (Qt, LGPL) |
| `customtkinter` / `ttkthemes` | Previous Tkinter interface |
| `Pillow` | Image handling |
| `python-docx` | DOCX export |
| `reportlab` | PDF export |
| `deep-translator` | Translation helper, not used by the interface |
| `google-auth-oauthlib` / `google-api-python-client` | Drive integration, not used by the interface |
| `fastapi` / `uvicorn` / `pydantic` | HTTP API (`python -m cli serve`) |
| `httpx` | API tests / HTTP client support |
| `winotify` | Optional Windows toast notifications |

## Interface

The desktop interface is in Portuguese. The sidebar has six screens:

| Screen | Purpose |
| --- | --- |
| Nova transcrição | Paste links or drop files, preview a link, choose playlist videos, set language, text source, device and quality per item, follow progress and log |
| Converter mídia | Convert one file or a batch, with simple and advanced options |
| Fila | Add, import, reorder, pause, retry and remove items |
| Biblioteca | Search, filter and open transcriptions; reader with find, export, AI improvement, revisions and chat; YouTube captions (author or automatic) fetched without transcribing again and compared with the transcription |
| Histórico | Every past attempt; reprocess or repeat |
| Configurações | Paths, performance, captions, components and models, notifications, Ollama, memory, theme and backup |

Useful shortcuts:

| Shortcut | Action |
| --- | --- |
| `Ctrl+L` | Go to the link field |
| `Enter` | Start with the links in the field (`Shift+Enter` adds a line) |
| `Escape` | Clear the current field; outside a field, offer to cancel the running job |
| `Ctrl+F` | Search the library, or find in the open text |
| `Alt+Up` / `Alt+Down` / `Alt+Home` | Move the selected queue items |
| `Del` / `Ctrl+C` | Remove / copy the selected queue items |

## Long audio (chunked transcription)

Whisper models often **hallucinate repetitive text** near the end of very long
files (for example multi-hour interviews). To reduce that failure mode:

| Setting | Default | Meaning |
| --- | --- | --- |
| `whisper_long_audio_threshold_seconds` | `600` | Only audios **longer than 10 minutes** are split |
| `whisper_chunk_seconds` | `300` | Each owned interval is at most **5 minutes** |
| `whisper_chunk_overlap_seconds` | `5` | Context repeated at boundaries and removed by timestamps |
| `whisper_prefer_silence_chunks` | `1` | Moves cuts toward a quiet point in the preceding 15 seconds |
| `whisper_vad_enabled` | `1` | Enables whisper.cpp VAD when a configured or nearby Silero model exists |
| `whisper_max_context` | `0` | Disables stored text context (`-1` restores the CLI default) |
| `whisper_suppress_nst` | `1` | Passes `--suppress-nst` when supported |

Pipeline:

```text
duration > 10 min
  -> split WAV into N owned intervals of ≤5 min (pure wave I/O)
  -> move each boundary backwards toward nearby silence
  -> prepend 5 s overlap to every chunk after the first
  -> whisper-cli once per chunk
  -> merge TXT + SRT with real offsets and remove overlap duplicates by timestamp
  -> cap exact contiguous repetition loops at two occurrences
  -> delete temporary chunk files
```

Audios **≤ 10 minutes** keep a single Whisper pass (no split).

Progress shows `Pedaço i/N`. Cancel stops the current chunk and cleans temps.
Chunked mode is wired from `core/worker.py` via `core/transcriber.py` and
`core/audio.py`.

## Streaming Pipeline

The streaming pipeline overlaps download and conversion work to reduce total
processing time.

```text
Traditional:  Download ----- 30s -> Convert -- 10s = 40s
Streaming:    Download ----- 30s
              Convert  ---- 10s                 = 30s
```

Enable it from:

```text
Configurações -> Converter enquanto baixa -> Salvar
```

## YouTube Cookies

Cookies may be required when YouTube returns:

```text
ERROR: Sign in to confirm you're not a bot
```

Export cookies from the browser session where YouTube is already logged in,
then configure the cookies file in the app settings.

Cookies expire periodically, so repeat the export when downloads start failing
with authentication or bot-check errors.

## Recommended Settings

| Setting | Typical value | Notes |
| --- | --- | --- |
| Threads | Number of physical CPU cores | Use `0` for automatic behavior when supported |
| Beam size | `5` | Balanced quality and speed |
| Best of | `1` | Default fast path |
| GPU CUDA | Enabled only with a CUDA-enabled `whisper.cpp` build | Leave disabled for CPU builds |
| Long-audio threshold | 10 minutes (`600` s) | Split only when longer |
| Chunk length | 5 minutes (`300` s) | Length of each Whisper piece |
| Best video quality | Off by default | Configurações → “Melhor qualidade de vídeo”; with **Guardar vídeo**, uses `bv*+ba/b`, richer YouTube clients, merge **MKV** if needed. Off = legacy `bestvideo+bestaudio` → MP4. |
| Best audio quality | Off by default | Configurações → “Melhor qualidade de áudio”: `ba/b` + better clients + sort by bitrate. Always builds **WAV 16 kHz mono** for Whisper; with **Guardar áudio**, also keeps HQ m4a/opus archive. Off = `bestaudio/best` → WAV. |
| ASR audio preprocess | `off` by default | Configurações → “Limpeza de áudio” (`off` / `light` / `speech`). Optional FFmpeg filters before Whisper (loudnorm, light denoise). Does **not** separate music beds or overlapping speakers. For difficult audio prefer a **medium** or **large** Whisper model (no automatic model switch). Snapshot is frozen per job/batch. |
| Output directory | A user-writable folder | For example `~/Downloads/Transcriptions` on Linux or a user folder on Windows |

### ASR audio preprocess (optional)

Whisper still struggles with loud music and mixed speech. The app can optionally run FFmpeg filters on the **work WAV** (16 kHz mono) before transcription:

| Preset | What it does |
| --- | --- |
| `off` | Legacy path — no extra filters (default) |
| `light` | High-pass / low-pass + loudness normalize |
| `speech` | Stronger speech band filters + denoise + dynamic norm (falls back to `light`/`off` if FFmpeg filters fail) |

Provenance (`source_audio_hash`, applied preset, filter graph) is stored with the transcription. Original local files, downloaded videos, and HQ audio archives are never modified — only the work WAV.

Configure these paths in the app instead of hard-coding platform-specific
defaults:

| Path | Example |
| --- | --- |
| FFmpeg | `ffmpeg` when available on `PATH`, otherwise the full binary path |
| Whisper CLI | Full path to `whisper-cli` or `whisper-cli.exe` |
| Model | Full path to a `ggml-*.bin` model file |
| Output | Any writable directory for generated audio, video, and transcript files |

## Troubleshooting

| Problem | Fix |
| --- | --- |
| `yt-dlp` not found | Install dependencies with `python -m pip install -r requirements.txt` |
| The app asks to prepare the data | Close every instance and run `python -m utils.data_upgrade --executar` (see [Data from versions before 4.0](#data-from-versions-before-40)) |
| The previous interface opened instead of the new one | PySide6 is missing: `python -m pip install -r requirements.txt` |
| Desktop launcher does not open | Check `Exec=` in the `.desktop` file, `~/.local/bin/youtube-transcriber` (or your wrapper), and `DOWN_YOUTUBE_ROOT` / `DOWN_YOUTUBE_VENV` |
| `customtkinter` not found | Reinstall dependencies in the launcher virtual environment (`pip install -r requirements.txt`) |
| YouTube asks for sign-in or bot confirmation | Export fresh cookies and configure them in Settings |
| HTTP 403 | Try fresh cookies, a different network, or a VPN |
| FFmpeg not found | Install FFmpeg or configure the exact binary path |
| GPU does not work | Rebuild `whisper.cpp` with the desired GPU backend, or disable GPU mode |
| Ollama does not connect | Confirm that `ollama serve` is running and the configured model exists |
| Chat returns no response | Check the Ollama URL, model name, and server logs |
| Transcript ends with endless repeated phrases | Reprocess with the default 5-minute overlap/silence-aware chunking; optionally test VAD, `max-context=0`, `--suppress-nst`, or a better Whisper model |
| Poor ASR with background music/noise | Try Configurações → Limpeza de áudio; use medium/large model. Filters do not separate music or overlapping voices |
| `maximum recursion depth exceeded` on long audio | Fixed in current tree: chunk progress must not re-enter the progress callback; pull latest `core/transcriber.py` |
| Playlist only processes one video | Use a pure `playlist?list=` URL, or enable expand for `watch?v=&list=`; each item still downloads with `noplaylist` |

## Long-term memory (optional)

After transcriptions are saved, the app can project text into a local RAG index
for library-wide questions:

```bash
# smoke against the user RAG DB of version 4.0
RAG_SQLITE_DB="$HOME/.youtube_transcriber/v2/youtube_rag.sqlite" \
./scripts/memory_smoke.sh "your question"
```

See `docs/guides/youtube-long-term-memory.md` and
`docs/plans/PLAN-youtube-ltm-rag.md` for architecture, env vars
(`RAG_SQLITE_DB`), and acceptance notes. Requires the `rag-sqlite` CLI on
`PATH` (or configured under Settings).

## Project Layout

```text
down-youtube/
  main.py                         GUI entry + sync URL mode (app.jobs create+wait)
  config.py                       settings and defaults (incl. long-audio / RAG)
  database.py                     SQLite: videos, transcripts, queue, history, chat, jobs
  requirements.txt                Python runtime dependencies
  AGENTS.md                       ESAA agent contract (optional local governance)

  assets/
    icon.svg                      app icon (vector source)
    icon-mono.svg                 monochrome variant (currentColor)
    icon.png / icon-*.png         raster exports for window / desktop launchers

  app/                            application layer (shared by GUI, CLI, API)
    jobs.py / queue.py            shared job queue, worker bridge, batches, pause
    library.py / history.py       library and history services
    conversion.py                 media conversion
    captions.py                   published captions as the text source
    revisions.py / chat.py        AI improvement and chat
    components.py / models_manager.py   yt-dlp updates and Whisper models
    diagnostics.py / devices.py   component state and device choice

  cli/                            python -m cli (jobs / library / serve)
  api/                            FastAPI app (POST/GET /v1/jobs, library, health)

  gui_qt/                         desktop interface (PySide6)
    window.py                     main window, prompts, startup and shutdown
    bridge.py                     runs services outside the main thread
    pages/                        one module per screen, plus reader, revisions, chat
    models/ widgets/              list models, thumbnails, cards and controls

  gui/                            previous Tkinter interface (main.py --antiga)

  core/
    worker.py                     pipeline orchestration (used by app.jobs)
    url_resolver.py               YouTube + multi-site classify/expand
    downloader.py                 yt-dlp (site-aware extractor_args)
    streaming_downloader.py       parallel download/conversion
    audio.py                      extract/normalize + long-audio split
    transcriber.py                whisper.cpp + chunked merge
    rag_bridge.py                 LTM projection for rag-sqlite
    exporter.py                   TXT, SRT, VTT, DOCX, PDF
    ollama_client.py              Ollama REST client

  integrations/
    notifications.py

  utils/
    backup.py                     SQLite Online Backup API + hash
    data_upgrade.py               prepares the v2 data folder
    portable.py

  docs/
    guides/
      web-api.md                  CLI + HTTP API guide
      youtube-long-term-memory.md
    plans/

  scripts/
    memory_smoke.sh

  tests/
    test_qt_*.py                  Qt screens (skipped without PySide6)
    test_*.py                     services, core, CLI, API, previous interface
    bench_gui_jobs.py             opt-in performance benchmark
```

## Database

Default path: `~/.youtube_transcriber/v2/youtube_transcriber.db` (or portable `data/v2/`).
Set `YT_TRANSCRIBER_DATA_DIR` to use another, isolated folder, for example in tests.

| Table | Purpose |
| --- | --- |
| `settings` | Key-value app configuration |
| `videos` | Video metadata, source URLs, channels, duration, and file paths |
| `transcriptions` | Transcript text, segment JSON, audio hash, and usage flag |
| `transcription_revisions` | Immutable-origin improvement drafts, approvals, selected proposals, faithful segments, and study Markdown |
| `translations` | Translated transcript text |
| `history` | Processing attempts, status, and timing |
| `jobs` / `batches` | **Shared** job queue for GUI, CLI, and API |
| `queue` | Queue of versions before 4.0; migrated once to `jobs` |
| `chat_sessions` | Ollama chat sessions per transcription |
| `chat_messages` | Individual chat messages |

## Backlog

### Entregue em 2026-07-30 — endurecimento ASR para vídeos longos

- [x] Dividir áudio acima de 10 minutos em intervalos próprios de 5 minutos.
- [x] Adicionar 5 segundos de sobreposição e remover duplicações por timestamps/ownership.
- [x] Preferir cortes próximos de silêncio e limitar loops consecutivos idênticos.
- [x] Integrar Silero VAD do `whisper-cli`, com autodetecção do modelo GGML.
- [x] Tornar `--max-context=0` e `--suppress-nst` proteções configuráveis.
- [x] Comparar perfis de 30, 10 e 5 minutos no áudio conhecido por alucinar; detalhes em [docs/qa/YT-ASR-CHUNK-HOTFIX-QA-001.md](docs/qa/YT-ASR-CHUNK-HOTFIX-QA-001.md).
- [x] Corrigir a migração automática das configurações legadas 60/30 para 10/5 minutos.

### Próximas validações

- [ ] Repetir o benchmark com outros vídeos conhecidos por alucinar e diferentes idiomas.
- [ ] Medir qualidade/tempo com Whisper Small versus Medium na GTX 1050 Ti.
- [ ] Ajustar limiar e duração máxima do VAD somente com evidência dos novos benchmarks.
- [ ] Avaliar um fluxo na interface para baixar/verificar o Silero VAD canônico.

## Changelog

### v4.0 — New desktop interface

- New PySide6 interface with six screens, now the default. The Tkinter interface
  stays available with `--antiga`.
- Paused and reorderable queue, download pause, options frozen per item, several links
  or files at once, playlist selection, and link preview.
- Published captions as a text source, with a side-by-side comparison between caption and Whisper; the Library shows where each text came from.
- Media conversion, library thumbnails, full pagination, reader with find and export.
- Component state, GPU choice, Whisper model manager and explicit `yt-dlp` updates.
- One job at a time across processes; cancel reaches jobs of other processes.
- Data moved to a `v2` folder, prepared by an explicit command that keeps the old data.
- Validation: [docs/qa/gui-qt-validation.md](docs/qa/gui-qt-validation.md); plan:
  [docs/plans/PLAN-gui-qt.md](docs/plans/PLAN-gui-qt.md).

### v3.5 — ASR anti-hallucination hardening

- Long audio now starts chunking above 10 minutes into 5-minute owned intervals.
- Five-second overlap, silence-aware boundaries, timestamp de-duplication, and exact-loop protection.
- Optional Silero VAD, `--max-context=0`, and `--suppress-nst` integration for `whisper-cli`.
- Legacy 60/30-minute settings migrate automatically to the hardened defaults.
- Benchmark and QA evidence: [docs/qa/YT-ASR-CHUNK-HOTFIX-QA-001.md](docs/qa/YT-ASR-CHUNK-HOTFIX-QA-001.md).

### v3.4 — AI transcript improvement (Biblioteca)

- Biblioteca **Aprimorar IA**: threaded improve with progress and cancel.
- Independent Ollama model setting (default `phi4-mini:latest`), separate from chat.
- Revisions as **draft / approved / rejected**; original text and hashes preserved.
- Side-by-side compare; per-item accept of corrections, suggestions, and outtakes.
- Dangerous shell-like commands are alerted and **never executed**.
- Views: Original, Aprimorada, Estudo.
- Search, stats, Chat IA, and RAG use the improved text **only after approval**.
- Export TXT / DOCX / PDF / SRT / VTT / Markdown follows the displayed version.
- Deactivating a revision restores and reindexes the original.
- Plan: [docs/plans/PLAN-transcript-improvement-phi4.md](docs/plans/PLAN-transcript-improvement-phi4.md); QA: [docs/qa/YT-TRANSCRIPT-IMPROVE-QA-001.md](docs/qa/YT-TRANSCRIPT-IMPROVE-QA-001.md).

### v3.3 — ASR preprocess and reliability

- Optional **ASR audio preprocess** before Whisper: Settings presets `off` / `light` / `speech` (FFmpeg filters; default `off`).
- Atomic WAV replace, provenance (`source_audio_hash`, applied preset/filter), job/batch preset freeze.
- Does not separate music beds or overlapping speakers; medium/large recommended for difficult audio.
- Job leases / heartbeat, orphan recovery, RAG queue fairness and retry behavior.
- Multisite identity hardening (`source_site` + `video_id`).
- Progress bars complete and keep per-stage snapshots; general stats panel (disk, CPU, threads).
- README desktop launcher paths made machine-agnostic.
- Plan: [docs/plans/PLAN-asr-audio-preprocess.md](docs/plans/PLAN-asr-audio-preprocess.md); QA: [docs/qa/YT-ASR-PREPROCESS-QA-001.md](docs/qa/YT-ASR-PREPROCESS-QA-001.md).

### v3.2 — Application layer (GUI + CLI + API)

- Shared `app/` layer: job queue, library facade, single worker bridge to `core.worker`.
- CLI: `python -m cli jobs|library|serve`.
- HTTP API: FastAPI on `127.0.0.1:8765` by default; optional `DOWN_YOUTUBE_API_TOKEN`.
- Desktop GUI migrates Download/Fila to `app.jobs` (same queue as CLI/API).
- Multi-site best-effort via yt-dlp (Vimeo, X/Twitter status URLs, etc.).
- Polished Light/Dark (Custom) ttk themes; Download/Biblioteca layout polish.
- Best video/audio quality options in Settings.
- App icon: `assets/icon.svg` (+ PNG exports); window icon on GUI start.
- Docs: [docs/guides/web-api.md](docs/guides/web-api.md).

### v3.1 — Long audio, playlists, and local RAG

- Introduced long-audio chunking for Whisper; the original 60/30-minute defaults were superseded by the v3.5 anti-hallucination profile.
- Playlist expansion into per-video jobs.
- Optional long-term memory via `rag-sqlite` (index on save, chat context, scopes).

### v3.0

- Added Ollama chat sessions with streamed responses and transcript context.
- Added SRT and VTT export with timecodes.
- Added context menus, hover tooltips, temporary status flashes, and enhanced logs.
- Added library usage flags, language filters, and direct access to original
  audio/video files.
- Added duplicate detection by audio hash.
- Added database backup and restore.

### v2.1

- Added a custom dark theme.
- Added NERD mode with detailed processing metrics.
- Added notification hooks.
- Added a functional conversion progress bar.
- Added real-time performance statistics.

### v2.0

- Added the streaming pipeline.
- Added cookies support.
- Added automatic `yt-dlp` detection.

## License

MIT
