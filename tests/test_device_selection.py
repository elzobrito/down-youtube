"""Processador, automático ou placa escolhida: vale o que o whisper-cli usou, não o que foi pedido."""

import json
from pathlib import Path
import shutil
import sys
import time
import wave

import pytest

from app import devices, jobs
from app.job_options import is_gpu_failure_error
from core.transcriber import Transcriber
from test_job_options import iso_opts

# Imita as mensagens do whisper-cli 1.9.1, conferidas na GTX 1050 Ti: sem a placa pedida
# ele segue na CPU e termina com código 0.
FAKE = r'''#!%(python)s
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
setup = json.load(open(here + "/setup.json"))
args = sys.argv[1:]
if setup["gpus"] is not None:
    if setup["gpus"]:
        print("ggml_cuda_init: found %%d CUDA devices (Total VRAM: 4031 MiB):" %% setup["gpus"], file=sys.stderr)
        for n in range(setup["gpus"]):
            print("  Device %%d: NVIDIA Placa %%d, compute capability 6.1, VMM: yes, VRAM: 4031 MiB" %% (n, n), file=sys.stderr)
    else:
        print("ggml_cuda_init: failed to initialize CUDA: no CUDA-capable device is detected", file=sys.stderr)
if args == ["-h"]:
    print("  -ng,       --no-gpu     [false  ] disable GPU")
    if setup.get("choose", True):
        print("  -dev N,    --device N   [0      ] GPU device ID (default: 0)")
    sys.exit()
open(here + "/calls.jsonl", "a").write(json.dumps(args) + "\n")
wanted = int(args[args.index("--device") + 1]) if "--device" in args else 0
gpu = "--no-gpu" not in args and wanted < (setup["gpus"] or 0)
name = "CUDA%%d" %% wanted if gpu else "CPU"
err = lambda text: print(text, file=sys.stderr, flush=True)
err("whisper_init_with_params_no_state: gpu_device = %%d" %% wanted)
if setup.get("model_error"):
    err("whisper_model_load: invalid model data (bad magic)")
    err("whisper_init_with_params_no_state: failed to load model")
    sys.exit(3)
err("whisper_model_load:        %%s total size =   487.01 MB" %% name)
err("whisper_backend_init_gpu: using %%s backend" %% name if gpu else "whisper_backend_init_gpu: no GPU found")
if gpu and setup.get("full"):
    err("ggml_backend_cuda_buffer_type_alloc_buffer: allocating 30.76 MiB on device 0: cudaMalloc failed: out of memory")
    err("30 ../sysdeps/unix/sysv/linux/wait4.c: No such file or directory.")
    sys.exit(139)
for part in ("conv", "encode", "cross", "decode"):
    err("whisper_init_state: compute buffer (%%s)   =   23.38 MB" %% part)
time.sleep(setup.get("seconds", 0))
audio = args[args.index("-f") + 1]
open(audio + ".txt", "w").write("texto")
open(audio + ".srt", "w").write("1\n00:00:00,000 --> 00:00:01,000\ntexto\n")
''' % {"python": sys.executable}


@pytest.fixture
def whisper(tmp_path):
    folder = tmp_path / "whisper"
    folder.mkdir()
    cli = folder / "whisper-cli"
    cli.write_text(FAKE, encoding="utf-8")
    cli.chmod(0o755)

    def setup(gpus, **more):
        Transcriber._cli_help_cache.clear()
        (folder / "setup.json").write_text(json.dumps({"gpus": gpus, **more}))
        (folder / "calls.jsonl").write_text("")
        return str(cli)

    setup.calls = lambda: [json.loads(line) for line in (folder / "calls.jsonl").read_text().splitlines()]
    yield setup
    Transcriber._cli_help_cache.clear()


@pytest.fixture
def sound(tmp_path):
    path = tmp_path / "fala.wav"
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", ""))
        out.writeframes(bytes(32000))
    return str(path)


def run(cli, sound, **options):
    logs = []
    whisper = Transcriber(cli_path=cli, model_path="m.bin", logger=logs.append, **options)
    return whisper.transcribe(sound, duration=1), whisper, "\n".join(logs)


def test_processor_is_forced(whisper, sound):
    done, used, _ = run(whisper(1), sound, use_gpu=False)
    assert done and used.backend == "CPU" and used.gpu_problem is None
    assert "--no-gpu" in whisper.calls()[0] and "--device" not in whisper.calls()[0]


def test_chosen_card_is_asked_for_and_confirmed(whisper, sound):
    done, used, _ = run(whisper(2), sound, use_gpu=True, gpu_index=1, require_gpu=True)
    assert done and used.backend == "CUDA1"
    call = whisper.calls()[0]
    assert call[call.index("--device") + 1] == "1"


@pytest.mark.parametrize("gpus,index,reason", [
    (0, None, "no CUDA-capable device"), (None, None, "não tem suporte a CUDA"), (1, 3, "placa 3 não existe"),
])
def test_automatic_says_why_the_card_was_not_used(whisper, sound, gpus, index, reason):
    done, used, log = run(whisper(gpus), sound, use_gpu=True, gpu_index=index)
    assert done and used.backend == "CPU" and reason in used.gpu_problem
    assert log.count("A GPU não foi usada") == 1 and reason in log


def test_required_card_stops_before_the_work_is_done_on_the_processor(whisper, sound):
    start = time.monotonic()
    done, used, _ = run(whisper(1, seconds=20), sound, use_gpu=True, gpu_index=2, require_gpu=True)
    assert done is None and time.monotonic() - start < 8  # não espera a transcrição inteira
    assert "placa 2 não existe" in used.last_error and is_gpu_failure_error(used.last_error)


def test_required_card_is_checked_even_when_the_work_ends_at_once(whisper, sound):
    done, used, _ = run(whisper(0), sound, use_gpu=True, gpu_index=0, require_gpu=True)
    assert done is None and "o CUDA não iniciou" in used.last_error


def test_old_program_that_cannot_choose(whisper, sound):
    done, used, _ = run(whisper(2, choose=False), sound, use_gpu=True, gpu_index=1)
    assert done is None and "não permite escolher" in used.last_error and whisper.calls() == []
    assert is_gpu_failure_error(used.last_error)
    assert run(whisper(2, choose=False), sound, use_gpu=True, gpu_index=0, require_gpu=True)[0]


def test_full_card_is_a_card_failure_and_a_bad_model_is_not(whisper, sound):
    _, used, _ = run(whisper(1, full=True), sound, use_gpu=True)
    assert is_gpu_failure_error(used.last_error)
    assert devices.gpu_failure_reason(used.last_error) == "faltou memória na placa de vídeo"
    _, used, _ = run(whisper(1, model_error=True), sound, use_gpu=True)
    assert not is_gpu_failure_error(used.last_error)
    assert "failed to load model" in devices.gpu_failure_reason(used.last_error)


# No trabalho


needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requer FFmpeg")


def work(iso_opts, cli, sound, options, answer, monkeypatch):
    from core import worker
    from database import set_setting

    model = Path(sound).with_name("m.bin")
    model.write_bytes(b"lmgg")
    for key, value in {"whisper_cli": cli, "whisper_model": str(model), "whisper_vad_enabled": "0",
                       "whisper_use_gpu": "0", "rag_enabled": "0", "notifications_enabled": "0",
                       "ffmpeg_path": shutil.which("ffmpeg"), "output_dir": str(iso_opts[1])}.items():
        set_setting(key, value)
    asked = []

    def ask(kind, **kw):
        asked.append((kind, kw["message"]))
        return type("Answer", (), {"accepted": answer, "timed_out": False})()

    monkeypatch.setattr(worker, "request_interaction", ask)
    job = jobs.create_job(path=sound, options=options, auto_start=False)
    assert jobs.get_job(job).options["device"] == options["device"]
    jobs.start_worker_loop()
    done = jobs.wait_job(job, timeout=40)
    jobs.stop_worker_loop(timeout=5)
    return done, asked


@needs_ffmpeg
def test_required_card_asks_before_changing(iso_opts, whisper, sound, monkeypatch):
    options = {"device": "gpu:3", "device_required": True}
    done, asked = work(iso_opts, whisper(1), sound, options, False, monkeypatch)
    assert done.status == "failed" and "placa 3 não existe" in done.error_message
    assert asked[0][0] == "cpu_fallback" and "placa 3 não existe" in asked[0][1]
    assert len(whisper.calls()) == 1  # recusado: nada roda no processador


@needs_ffmpeg
def test_change_is_recorded_with_the_reason(iso_opts, whisper, sound, monkeypatch):
    from app import diagnostics

    done, asked = work(iso_opts, whisper(1, full=True), sound, {"device": "gpu:0", "device_required": True}, True, monkeypatch)
    assert done.status == "done" and len(asked) == 1
    assert "--no-gpu" in whisper.calls()[1]
    shown = done.progress["by_stage"]["nerd_transcription"]["backend"]
    assert shown == "whisper.cpp · CPU · sem GPU: faltou memória na placa de vídeo"
    last = diagnostics.last_run()  # vem da execução: foi pedida a placa, foi usado o processador
    assert last["backend"] == "CPU" and "faltou memória" in last["reason"]


# Placas


def test_cards_come_from_the_program(whisper):
    assert devices.list_gpus(whisper(2)) == [
        {"device": "gpu:0", "name": "NVIDIA Placa 0", "memory_mib": 4031},
        {"device": "gpu:1", "name": "NVIDIA Placa 1", "memory_mib": 4031}]
    assert devices.list_gpus(whisper(0)) == devices.list_gpus(whisper(None)) == []
    with pytest.raises(devices.ToolError, match="Não encontrado"):
        devices.list_gpus("/nao/existe")


def test_short_transcription_confirms_the_device(iso_opts, whisper, sound, monkeypatch):
    values = {"whisper_cli": whisper(1), "whisper_model": sound, "whisper_use_gpu": True}
    assert devices.confirm(values) == {"backend": "CUDA0", "reason": None}
    assert devices.confirm({**values, "whisper_use_gpu": False})["backend"] == "CPU"
    whisper(0)
    assert "o CUDA não iniciou" in devices.confirm(values)["reason"]
    whisper(1, model_error=True)
    with pytest.raises(devices.ToolError, match="failed to load model"):
        devices.confirm(values)
    monkeypatch.setattr(jobs, "has_active_work", lambda: True)
    with pytest.raises(devices.ToolError, match="Espere a fila"):
        devices.confirm(values)
