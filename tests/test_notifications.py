"""Avisos na área de trabalho, sem enviar nada ao sistema real."""

import os
import sys

import pytest

from integrations import notifications


@pytest.fixture
def program(tmp_path, monkeypatch):
    """notify-send de mentira, executado de verdade, que grava o que recebeu."""
    def install(code="exit 0"):
        script = tmp_path / "notify-send"
        script.write_text(f'#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a" >> "{tmp_path}/args"; done\n{code}\n')
        script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin")
        return tmp_path / "args"

    monkeypatch.setattr(notifications.sys, "platform", "linux")
    return install


linux = pytest.mark.skipif(sys.platform == "win32", reason="script de shell")


@linux
def test_linux_sends_title_and_escaped_body(program):
    args = program()
    assert notifications.notify_completion("-Título", "Rock & <Roll>") is True
    sent = args.read_text().splitlines()
    assert sent[-3:] == ["--", "-Título", "Rock &amp; &lt;Roll&gt;"]
    assert "YouTube Transcriber" in sent and "dialog-error" not in sent
    notifications.notify_completion("t", "m", success=False)
    assert "dialog-error" in args.read_text().splitlines()


@linux
def test_linux_refusal_and_silence_are_errors(program, monkeypatch, capsys):
    program("echo sem servidor >&2; exit 1")
    assert notifications.notify_completion("t", "m") is None
    assert "sem servidor" in capsys.readouterr().out

    def stuck(*args, **options):
        assert options["timeout"] <= 5
        raise notifications.subprocess.TimeoutExpired("notify-send", options["timeout"])

    monkeypatch.setattr(notifications.subprocess, "run", stuck)
    assert notifications.notify_completion("t", "m") is None


def test_missing_program_is_reported(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(notifications.sys, "platform", "linux")
    assert notifications.notify_completion("t", "m") is False
    monkeypatch.setitem(sys.modules, "winotify", None)
    monkeypatch.setattr(notifications.sys, "platform", "win32")
    assert notifications.notify_completion("t", "m") is False


@linux
def test_worker_notifies_only_when_enabled(program, monkeypatch):
    from core import worker as module
    args = program()
    worker = module.TranscriberWorker(lambda text: None, print, print)
    for enabled, expected in (("0", False), ("1", True)):
        monkeypatch.setattr(module, "get_setting", lambda key, value=enabled: value)
        worker._notify("Processamento Concluido", "Finalizado")
        assert args.exists() is expected
