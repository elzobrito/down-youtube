"""Avisos na área de trabalho: winotify no Windows e notify-send no Linux."""

import shutil
import subprocess
import sys
from html import escape
from pathlib import Path

APP_NAME = "YouTube Transcriber"
ICON = Path(__file__).resolve().parents[1] / "assets" / "icon-512.png"


def notify_completion(title, message, success=True):
    """
    Envia uma notificação de desktop

    Args:
        title: Título da notificação
        message: Mensagem da notificação
        success: False muda o som (Windows) ou o ícone (Linux) para o de erro

    Returns:
        True: Notificação enviada com sucesso
        False: winotify ou notify-send não instalado
        None: Erro ao enviar notificação
    """
    if sys.platform.startswith("win"):
        return _notify_windows(title, message, success)
    return _notify_send(title, message, success)


def _notify_send(title, message, success):
    program = shutil.which("notify-send")
    if not program:
        return False
    icon = str(ICON) if success and ICON.is_file() else "dialog-information" if success else "dialog-error"
    # O corpo aceita marcação: sem o escape, um título com "&" ou "<" sumiria.
    command = [program, "--app-name", APP_NAME, "--icon", icon,
               "--hint", "string:desktop-entry:youtube-transcriber",
               "--", str(title), escape(str(message), quote=False)]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=5)
        return True
    except (OSError, subprocess.SubprocessError) as e:
        detail = (getattr(e, "stderr", None) or b"").decode(errors="replace").strip()
        print(f"⚠️ Erro ao enviar notificação: {detail or e}")
        return None


def _notify_windows(title, message, success):
    try:
        from winotify import Notification, audio
    except ImportError:
        # winotify não instalado - retorno silencioso OK
        return False

    try:
        toast = Notification(
            app_id=APP_NAME,
            title=title,
            msg=message,
            duration="short",
        )

        # Áudio baseado em sucesso/erro
        if success:
            toast.set_audio(audio.Default, loop=False)
        else:
            toast.set_audio(audio.SMS, loop=False)

        toast.show()
        return True
    except Exception as e:
        # Erro ao enviar notificação
        print(f"⚠️ Erro ao enviar notificação: {e}")
        return None
