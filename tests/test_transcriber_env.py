import io
import os
import subprocess

import pytest
from pathlib import Path

from core.transcriber import Transcriber, WhisperDiagnostics


def test_transcriber_adds_cli_directory_to_ld_library_path(monkeypatch, tmp_path):
    cli_path = tmp_path / "whisper.cpp" / "bin" / "whisper-cli"
    cli_path.parent.mkdir(parents=True)
    cli_path.write_text("#!/bin/sh\n", encoding="utf-8")

    cuda_home = tmp_path / "cuda"
    cuda_lib = cuda_home / "lib64"
    cuda_lib.mkdir(parents=True)

    monkeypatch.setenv("CUDA_HOME", str(cuda_home))
    monkeypatch.setenv("LD_LIBRARY_PATH", "/existing/lib")

    env = Transcriber(cli_path=str(cli_path))._build_subprocess_env()

    paths = env["LD_LIBRARY_PATH"].split(":")
    assert paths[0] == str(cli_path.parent)
    assert str(cuda_lib) in paths
    assert "/existing/lib" in paths


def test_transcriber_leaves_path_lookup_cli_without_ld_library_path(monkeypatch):
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    monkeypatch.setattr(Transcriber, "_cuda_library_paths", staticmethod(lambda env: []))

    env = Transcriber(cli_path="whisper-cli")._build_subprocess_env()

    assert "LD_LIBRARY_PATH" not in env
    assert env["PYTHONIOENCODING"] == "utf-8"


def test_transcriber_adds_existing_cuda_library_paths(monkeypatch, tmp_path):
    cuda_home = tmp_path / "cuda-home"
    cuda_path = tmp_path / "cuda-path"
    cuda_home_lib = cuda_home / "lib64"
    cuda_path_lib = cuda_path / "lib64"
    cuda_home_lib.mkdir(parents=True)
    cuda_path_lib.mkdir(parents=True)

    monkeypatch.setenv("CUDA_HOME", str(cuda_home))
    monkeypatch.setenv("CUDA_PATH", str(cuda_path))

    paths = Transcriber._cuda_library_paths(dict(os.environ))

    assert str(cuda_home_lib) in paths
    assert str(cuda_path_lib) in paths


def _run_transcribe_with_fake_popen(monkeypatch, tmp_path, *, use_gpu, help_text, calls=1):
    audio = tmp_path / "sample.wav"
    audio.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
    txt_out = Path(str(audio) + ".txt")
    txt_out.write_text("ola mundo\n", encoding="utf-8")

    captured_cmds = []
    logs = []

    class FakeProc:
        def poll(self):
            return 0

        def wait(self):
            return 0

    def fake_popen(cmd, **_kwargs):
        captured_cmds.append(list(cmd))
        return FakeProc()

    monkeypatch.setattr("core.transcriber.subprocess.Popen", fake_popen)

    tr = Transcriber(
        cli_path=str(tmp_path / "whisper-cli"),
        model_path=str(tmp_path / "ggml-small.bin"),
        language="portuguese",
        threads=4,
        beam_size=1,
        best_of=1,
        use_gpu=use_gpu,
        logger=logs.append,
    )
    monkeypatch.setattr(tr, "_get_cli_help", lambda: help_text)

    for _ in range(calls):
        res = tr._transcribe_single(str(audio), output_dir=str(tmp_path), duration=10.0)
        assert res is not None

    return captured_cmds, logs


def test_transcriber_gpu_enabled_keeps_command_unchanged(monkeypatch, tmp_path):
    help_text = "  -ng, --no-gpu [false] disable GPU\n  --beam-size [5]\n"
    cmds, logs = _run_transcribe_with_fake_popen(
        monkeypatch, tmp_path, use_gpu=True, help_text=help_text
    )

    assert len(cmds) == 1
    assert "--no-gpu" not in cmds[0]
    assert "-ng" not in cmds[0]
    assert any("GPU solicitada" in msg for msg in logs)
    assert not any("GPU ativada" in msg or "observado: CUDA" in msg for msg in logs)


def test_transcriber_gpu_disabled_passes_no_gpu_when_supported(monkeypatch, tmp_path):
    help_text = "  -ng, --no-gpu [false] disable GPU\n  --beam-size [5]\n"
    cmds, logs = _run_transcribe_with_fake_popen(
        monkeypatch, tmp_path, use_gpu=False, help_text=help_text
    )

    assert len(cmds) == 1
    assert "--no-gpu" in cmds[0]
    assert not any("não foi possível impor CPU" in msg for msg in logs)


def test_transcriber_gpu_disabled_warns_once_when_no_gpu_unsupported(monkeypatch, tmp_path):
    help_text = "  --beam-size [5]\n  --best-of [5]\n"
    cmds, logs = _run_transcribe_with_fake_popen(
        monkeypatch, tmp_path, use_gpu=False, help_text=help_text, calls=2
    )

    assert len(cmds) == 2
    assert all("--no-gpu" not in cmd for cmd in cmds)
    warnings = [msg for msg in logs if "não foi possível impor CPU" in msg]
    assert len(warnings) == 1


# Startup excerpts from the installed whisper-cli, ggml-small + Silero VAD.
GPU_LOG = """ggml_cuda_init: found 1 CUDA devices (Total VRAM: 4031 MiB):
whisper_init_with_params_no_state: use gpu    = 1
whisper_model_load:        CUDA0 total size =   487.01 MB
whisper_backend_init_gpu: device 0: CUDA0 (type: 1)
whisper_backend_init_gpu: found GPU device 0: CUDA0 (type: 1, cnt: 0)
whisper_backend_init_gpu: using CUDA0 backend
whisper_init_state: compute buffer (conv)   =   23.38 MB
whisper_init_state: compute buffer (encode) =   33.85 MB
whisper_init_state: compute buffer (cross)  =    6.20 MB
whisper_init_state: compute buffer (decode) =   98.21 MB
whisper_full: VAD is enabled, processing speech segments only
whisper_backend_init_gpu: no GPU found
whisper_vad_init_context: compute buffer (VAD)   =    1.60 MB
"""

CPU_LOG = """ggml_cuda_init: found 1 CUDA devices (Total VRAM: 4031 MiB):
whisper_init_with_params_no_state: use gpu    = 0
whisper_model_load:          CPU total size =   487.01 MB
whisper_backend_init_gpu: no GPU found
whisper_init_state: compute buffer (conv)   =   22.42 MB
whisper_init_state: compute buffer (encode) =   33.85 MB
whisper_init_state: compute buffer (cross)  =    6.20 MB
whisper_init_state: compute buffer (decode) =   97.28 MB
whisper_full: VAD is enabled, processing speech segments only
whisper_backend_init_gpu: no GPU found
whisper_vad_init_context: compute buffer (VAD)   =    1.60 MB
"""

OFF_LOG = """ggml_cuda_init: failed to initialize CUDA: no CUDA-capable device is detected
whisper_init_with_params_no_state: use gpu    = 1
whisper_model_load:          CPU total size =   487.01 MB
whisper_backend_init_gpu: device 0: CPU (type: 0)
whisper_backend_init_gpu: no GPU found
whisper_init_state: compute buffer (conv)   =   22.42 MB
whisper_init_state: compute buffer (encode) =   33.85 MB
whisper_init_state: compute buffer (cross)  =    6.20 MB
whisper_init_state: compute buffer (decode) =   97.28 MB
whisper_full: VAD is enabled, processing speech segments only
whisper_backend_init_gpu: no GPU found
whisper_vad_init_context: compute buffer (VAD)   =    1.60 MB
"""


@pytest.mark.parametrize("log,backend", [(GPU_LOG, "CUDA0"), (CPU_LOG, "CPU"), (OFF_LOG, "CPU")])
def test_real_backend_diagnostics_before_vad(log, backend):
    diag = WhisperDiagnostics()
    stream = io.BytesIO(log.encode())
    diag.read(stream, final=True)
    assert diag.capable is True
    assert diag.backend == backend


@pytest.mark.parametrize("log", [
    GPU_LOG.split("whisper_model_load:")[0],
    GPU_LOG.split("whisper_init_state:")[0],
    GPU_LOG.replace("using CUDA0", "using CUDA1"),
    GPU_LOG.replace("CUDA0 total size", "CPU total size"),
    GPU_LOG.replace("whisper_init_state: compute buffer (conv)",
                    "whisper_backend_init_gpu: failed to initialize CUDA0 backend\n"
                    "whisper_init_state: compute buffer (conv)"),
    GPU_LOG.replace("whisper_full: VAD", "whisper_backend_init_gpu: failed to initialize CUDA0 backend\n"
                    "whisper_full: VAD"),
    "whisper_vad: VAD is enabled\n" + GPU_LOG,
    "whisper_backend_init_gpu: using CUDA0 backend\n" +
    GPU_LOG.replace("whisper_backend_init_gpu: using CUDA0 backend\n", ""),
    "ggml_cuda_init: found 1 CUDA devices\nwhisper_backend_init_gpu: no GPU found",
    "",
])
def test_ambiguous_or_failed_backend_never_claims_cuda(log):
    diag = WhisperDiagnostics()
    diag.read(io.BytesIO(log.encode()), final=True)
    assert diag.backend is None


def test_decoder_keeps_partial_lines_and_ignores_vad():
    diag = WhisperDiagnostics()
    log = GPU_LOG.replace("whisper_full:", "whisper_vad:")
    for pos in range(0, len(log), 13):
        diag.read(io.BytesIO(log[pos:pos + 13].encode()))
    assert diag.backend == "CUDA0"


def test_no_gpu_short_option_only(monkeypatch, tmp_path):
    cmds, logs = _run_transcribe_with_fake_popen(
        monkeypatch, tmp_path, use_gpu=False, help_text="-ng [false] disable GPU"
    )
    assert "-ng" in cmds[0] and "--no-gpu" not in cmds[0]
    assert not any("não foi possível impor CPU" in msg for msg in logs)


def test_immediate_exit_large_diagnostic_and_missing_monitor(tmp_path, monkeypatch):
    events = []
    audio = tmp_path / "short.wav"
    audio.touch()
    err = tmp_path / "whisper.err"

    def spawn(command, stderr, **kw):
        stderr.write(b"x" * 200000 + b"\n" + GPU_LOG.encode())
        Path(str(audio) + ".txt").touch()
        return type("Process", (), {"pid": 777, "poll": lambda self: 0,
                                    "wait": lambda self: 0})()

    tr = Transcriber(use_gpu=True, progress_callback=events.append)
    monkeypatch.setattr(tr, "_create_temp_error_file", lambda: str(err))
    monkeypatch.setattr(tr, "_get_cli_help", lambda: "")
    monkeypatch.setattr("core.transcriber.subprocess.Popen", spawn)
    monkeypatch.setattr("utils.runtime_stats.shutil.which", lambda name: None)
    assert tr.transcribe(str(audio), duration=1)
    assert not err.exists()
    assert events[-1]["backend"] == "CUDA0"
    assert events[-1]["gpu_requested"] and events[-1]["gpu_capable"]
    assert "pid" not in events[-1] and events[-1].get("gpu_percent") is None


def test_missing_binary_removes_diagnostic(tmp_path, monkeypatch):
    audio = tmp_path / "short.wav"
    audio.touch()
    err = tmp_path / "whisper.err"
    tr = Transcriber(cli_path=str(tmp_path / "missing"))
    monkeypatch.setattr(tr, "_create_temp_error_file", lambda: str(err))
    assert tr.transcribe(str(audio), duration=1) is None
    assert tr.last_error and not err.exists()


def test_cancel_whisper_reaps_unresponsive_child(tmp_path, monkeypatch):
    class Stubborn:
        stopped = False
        terminated = False

        def poll(self):
            return -9 if self.stopped else None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout):
            if not self.stopped:
                raise subprocess.TimeoutExpired("whisper", timeout)
            return -9

        def kill(self):
            self.stopped = True

    proc = Stubborn()
    audio = tmp_path / "short.wav"
    audio.touch()
    err = tmp_path / "whisper.err"
    tr = Transcriber(cancel_check_callback=lambda: True)
    monkeypatch.setattr(tr, "_get_cli_help", lambda: "")
    monkeypatch.setattr(tr, "_create_temp_error_file", lambda: str(err))
    monkeypatch.setattr("core.transcriber.subprocess.Popen", lambda *a, **kw: proc)
    assert tr.transcribe(str(audio), duration=1) is None
    assert tr.last_error == "Processamento cancelado"
    assert proc.terminated and proc.stopped and not err.exists()
