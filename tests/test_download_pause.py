"""Pausar e retomar o download ativo: servidor local, yt-dlp e executor reais."""

import http.server
import re
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from app import jobs, queue
from config import Config
from core.download_process import PausedDownload
from database import init_database, set_setting

HALF = 400_000


def media(path, seconds):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=64x64:r=10:d={seconds}",
                    "-f", "lavfi", "-i", f"anoisesrc=d={seconds}:r=48000", "-c:v", "mpeg4", "-c:a", "pcm_s16le",
                    "-f", "mov", str(path)], check=True)
    return path.read_bytes()


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    folder = tmp_path_factory.mktemp("clips")
    a, b, longer = media(folder / "a.mov", 12), media(folder / "b.mov", 12), media(folder / "c.mov", 14)
    assert len(a) == len(b) < len(longer) and a[:HALF] != b[:HALF]
    return SimpleNamespace(a=a, same_size=b, longer=longer)


@pytest.fixture
def site(clips):
    """Entrega HALF bytes e espera `go`. `ranges` liga a retomada."""
    state = SimpleNamespace(data=clips.a, files={}, headers={}, ranges=True, status=200, go=threading.Event(),
                            starts=[])

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.answer(False)

        def do_GET(self):
            self.answer(True)

        def answer(self, body):
            if state.status != 200:
                self.send_error(state.status)
                return
            held = self.path not in state.files
            data, asked = state.files.get(self.path, state.data), re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
            first, last = 0, len(data) - 1
            if asked and state.ranges:
                first, last = int(asked[1]), int(asked[2] or last)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {first}-{last}/{len(data)}")
            else:
                self.send_response(200)
            for name, value in state.headers.items():
                self.send_header(name, value)
            kinds = {".mpd": "application/dash+xml", ".html": "text/html", ".vtt": "text/vtt"}
            self.send_header("Content-Type", kinds.get(self.path[self.path.rfind("."):], "video/quicktime"))
            self.send_header("Content-Length", str(last - first + 1))
            self.end_headers()
            if not body:
                return
            if not (asked and asked[2]):  # as conferências pedem um trecho com fim
                state.starts.append(first)
            try:
                if not held:
                    self.wfile.write(data[first:last + 1])
                    return
                self.wfile.write(data[first:min(last + 1, max(first, HALF))])
                self.wfile.flush()
                if last >= HALF:
                    state.go.wait()
                    self.wfile.write(data[max(first, HALF):last + 1])
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}/clipe.mov"
    yield state
    state.go.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
def env(tmp_path, monkeypatch, site):
    monkeypatch.setenv("YT_TRANSCRIBER_DATA_DIR", str(tmp_path / "data"))
    Config._instance = None
    init_database()
    out = tmp_path / "data" / "saida"
    for key, value in (("output_dir", str(out)), ("ffmpeg_path", shutil.which("ffmpeg")), ("use_streaming_pipeline", "0"),
                       ("notifications_enabled", "0")):
        set_setting(key, value)
    heard = []

    def transcription(worker, audio_path, *args, **kwargs):
        heard.append(open(audio_path, "rb").read())
        worker._cleanup(audio_path, False)
        return "success"

    monkeypatch.setattr("core.worker.TranscriberWorker._run_transcription", transcription)
    jobs.set_process_function(None)
    yield SimpleNamespace(site=site, out=out, heard=heard)
    site.go.set()
    jobs.stop_worker_loop(timeout=15)
    Config._instance = None


def until(check, timeout=120):
    """O prazo cobre a partida do yt-dlp, que demora com a máquina ocupada."""
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "não aconteceu a tempo"
        time.sleep(.02)


def status(job_id):
    return jobs.get_job(job_id).status


def files(env):
    return sorted(p.name for p in env.out.rglob("*") if p.is_file()) if env.out.exists() else []


def started(env, **options):
    job_id = queue.add_item(env.site.url, options=options, status="queued", batch_id="lote", auto_start=True)
    until(lambda: jobs.can_pause_download(jobs.get_job(job_id)))
    return job_id


def paused(env, **options):
    job_id = started(env, **options)
    pause(job_id)
    return job_id


def pause(job_id):
    """A pausa em si tem prazo próprio: o yt-dlp já está baixando."""
    assert jobs.pause_download(job_id)
    until(lambda: jobs.get_job(job_id).paused_at, 20)


def finish(env, job_id, expected="done"):
    env.site.go.set()
    queue.resume_item(job_id)
    until(lambda: status(job_id) == expected)
    # O arquivo temporário do trabalho sai logo depois do estado final.
    until(lambda: not PausedDownload(job_id).exists())
    return jobs.get_job(job_id)


@pytest.mark.parametrize("keep_video", [False, True])
def test_pause_frees_the_turn_survives_a_restart_and_resumes(env, keep_video):
    job_id = paused(env, keep_video=keep_video)
    job = jobs.get_job(job_id)
    assert (job.status, job.attempt, job.executor_pid, job.error_message) == ("queued", 1, None, None)
    assert "guardados" in job.log_tail
    assert files(env) == ["clipe.mov.part"] and not list(env.out.glob("*.part"))

    jobs.set_process_function(lambda job: {"status": "done"})
    other = queue.add_item("https://exemplo.com/outro", status="queued", auto_start=True)
    until(lambda: status(other) == "done")
    jobs.set_process_function(None)

    jobs.stop_worker_loop(timeout=15)
    Config._instance = None  # o aplicativo abre de novo
    jobs.start_worker_loop()
    time.sleep(.7)
    assert jobs.get_job(job_id).paused_at and files(env) == ["clipe.mov.part"]

    size = (env.out / ".pausados" / job_id / "clipe.mov.part").stat().st_size
    job = finish(env, job_id)
    assert job.attempt == 1 and env.site.starts[-1] == size > HALF / 2
    assert "Retomando o download" in job.log_tail and "não aceitou" not in job.log_tail
    assert files(env) == (["clipe.mov"] if keep_video else [])
    if keep_video:
        assert (env.out / "clipe.mov").read_bytes() == env.site.data
    assert len(env.heard) == 1


def test_resumed_audio_is_the_same_as_without_a_pause(env):
    finish(env, paused(env))
    whole = queue.add_item(env.site.url, options={"on_duplicate": "reprocess"}, status="queued", auto_start=True)
    until(lambda: status(whole) == "done")
    assert env.heard[0] == env.heard[1]


def test_pause_is_offered_only_when_the_server_accepts_resuming(env):
    env.site.ranges = False
    job_id = queue.add_item(env.site.url, status="queued", batch_id="lote", auto_start=True)
    until(lambda: (jobs.get_job(job_id).progress or {}).get("by_stage", {}).get("download", {}).get("download_active"))
    time.sleep(.5)
    assert not jobs.pause_download(job_id)
    jobs.cancel_job(job_id)
    until(lambda: status(job_id) == "cancelled")
    assert files(env) == []


CHANGED = "mudou ou não pôde ser conferido"


@pytest.mark.parametrize("change, notice", [
    ("refuse", "não aceitou continuar"), ("longer", CHANGED), ("same size", CHANGED), ("same start", CHANGED)])
def test_restarts_with_notice_when_it_cannot_continue(env, clips, change, notice):
    env.site.headers = {"ETag": '"1"'} if change == "same start" else {}
    job_id = paused(env, keep_video=True)
    if change == "refuse":
        env.site.ranges = False
    elif change == "same start":  # só o servidor sabe que mudou
        env.site.data = clips.a[:HALF] + clips.same_size[HALF:]
        env.site.headers = {"ETag": '"2"'}
    else:
        env.site.data = clips.longer if change == "longer" else clips.same_size
    job = finish(env, job_id)
    assert notice in job.log_tail and job.attempt == 1
    assert files(env) == ["clipe.mov"] and (env.out / "clipe.mov").read_bytes() == env.site.data


def frames(source, *options):
    """Os quadros decodificados: identificam a faixa depois da mesclagem."""
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), *options, "-f", "framemd5", "-"],
                          check=True, capture_output=True).stdout


@pytest.mark.parametrize("swap", [None, "video"])
def test_finished_track_is_checked_too(env, tmp_path, swap):
    """Vídeo e áudio separados: pausa no áudio, com o vídeo já completo."""
    def track(name, *options):
        path = tmp_path / name
        subprocess.run(["ffmpeg", "-y", "-v", "error", *options, str(path)], check=True)
        return path

    def picture(name, hue):
        return track(name, "-f", "lavfi", "-i", f"testsrc2=s=64x64:r=10:d=12,hue=h={hue}", "-c:v", "mpeg4", "-g", "1")

    first, second = picture("v1.mp4", 0), picture("v2.mp4", 90)
    sound = track("a.mp4", "-f", "lavfi", "-i", "anoisesrc=d=30:r=48000", "-c:a", "aac", "-b:a", "192k")
    size = max(first.stat().st_size, second.stat().st_size)
    same = {path: path.read_bytes().ljust(size, b"\0") for path in (first, second)}
    env.site.data = sound.read_bytes()
    assert len(env.site.data) > HALF
    base = env.site.url.rsplit("/", 1)[0]
    env.site.files = {"/v.mp4": same[first], "/clipe.mpd": f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT12S"><Period>
<AdaptationSet mimeType="video/mp4"><Representation id="v" bandwidth="100000" width="64" height="64" codecs="mp4v.20.9">
<BaseURL>{base}/v.mp4</BaseURL></Representation></AdaptationSet>
<AdaptationSet mimeType="audio/mp4"><Representation id="a" bandwidth="192000" codecs="mp4a.40.2">
<BaseURL>{base}/a.mp4</BaseURL></Representation></AdaptationSet></Period></MPD>""".encode()}
    env.site.url = f"{base}/clipe.mpd"
    job_id = started(env, keep_video=True)

    def on_sound():
        """Entre as duas faixas nada está baixando, e a pausa seria recusada."""
        job = jobs.get_job(job_id)
        size = job.progress["by_stage"]["download"]["total_mb"] * 1024 ** 2
        return round(size) == len(env.site.data) and jobs.can_pause_download(job)

    until(on_sound)
    pause(job_id)
    assert len(files(env)) == 2 and sum(name.endswith(".part") for name in files(env)) == 1
    if swap:
        env.site.files["/v.mp4"] = same[second]
    job = finish(env, job_id)
    result, = env.out.glob("*.mp4")
    assert files(env) == [result.name] and (CHANGED in job.log_tail) == bool(swap)
    assert frames(result, "-map", "0:v") == frames(second if swap else first, "-map", "0:v")
    assert frames(result, "-map", "0:a") == frames(sound)


def test_failed_resume_leaves_no_partial_file(env):
    job_id = paused(env)
    env.site.status = 404
    assert finish(env, job_id, "failed").error_message
    assert files(env) == []


def test_cancel_after_resuming_leaves_no_partial_file(env):
    job_id = paused(env)
    queue.resume_item(job_id)
    until(lambda: jobs.can_pause_download(jobs.get_job(job_id)))
    assert jobs.cancel_job(job_id)
    until(lambda: status(job_id) == "cancelled")
    assert files(env) == []


def test_pause_twice(env):
    job_id = paused(env)
    queue.resume_item(job_id)
    until(lambda: jobs.can_pause_download(jobs.get_job(job_id)))
    pause(job_id)
    assert files(env) == ["clipe.mov.part"]
    finish(env, job_id)
    assert files(env) == [] and len(env.heard) == 1


@pytest.mark.parametrize("action", [
    lambda i: jobs.cancel_job(i), lambda i: queue.remove_item(i), lambda i: queue.remove_items([i]),
    lambda i: queue.clear_queue(), lambda i: queue.cancel_batch("lote")])
def test_leaving_the_queue_erases_the_partial_at_once(env, action):
    job_id = paused(env)
    mine = env.out / "do usuário.part"
    mine.write_bytes(b"x")
    action(job_id)
    assert files(env) == [mine.name] and not (env.out / ".pausados").exists()


def test_partial_of_a_lost_job_is_erased_on_start(env):
    job_id = paused(env)
    jobs.stop_worker_loop(timeout=15)
    from database import _connect
    with _connect() as conn:
        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    jobs.start_worker_loop()
    assert files(env) == []


def test_pause_after_the_download_lets_the_item_finish(env, monkeypatch):
    from core.downloader import Downloader
    real = Downloader.download_audio

    def late(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        jobs._active_worker.pausar()
        return result

    monkeypatch.setattr(Downloader, "download_audio", late)
    env.site.go.set()
    job_id = queue.add_item(env.site.url, status="queued", auto_start=True)
    until(lambda: status(job_id) == "done")
    assert "terminou antes da pausa" in jobs.get_job(job_id).log_tail and files(env) == []


def test_failure_to_store_the_partial_still_pauses(env, monkeypatch):
    def full(*args):
        raise OSError("disco cheio")

    monkeypatch.setattr("core.download_process.os.replace", full)
    job_id = paused(env)
    assert files(env) == [] and "recomeçará do início" in jobs.get_job(job_id).log_tail
