"""Sessão do navegador para sites que exigem login (contratos, seção 4).

O trabalho guarda só o nome do navegador. O yt-dlp lê os cookies na hora do
download, em memória, e eles nunca passam pelo banco, pelo log ou pela tela.
"""

import os
import sys
from pathlib import Path

BROWSERS = {
    "firefox": "Firefox", "chrome": "Chrome", "chromium": "Chromium", "brave": "Brave",
    "edge": "Edge", "opera": "Opera", "vivaldi": "Vivaldi",
}

# Perfis no Linux, nos lugares em que o yt-dlp procura.
_LINUX = {
    "firefox": (".config/mozilla/firefox", ".mozilla/firefox", "snap/firefox/common/.mozilla/firefox",
                ".var/app/org.mozilla.firefox/.mozilla/firefox",
                ".var/app/org.mozilla.firefox/config/mozilla/firefox"),
    "chrome": (".config/google-chrome",),
    "chromium": (".config/chromium",),
    "brave": (".config/BraveSoftware/Brave-Browser",),
    "edge": (".config/microsoft-edge",),
    "opera": (".config/opera",),
    "vivaldi": (".config/vivaldi",),
}


def available_browsers():
    """Navegadores com perfil neste computador, como {código: nome}."""
    if not sys.platform.startswith("linux"):
        return dict(BROWSERS)
    home = Path.home()
    config = os.environ.get("XDG_CONFIG_HOME")

    def found(relative):
        if config and relative.startswith(".config/"):
            return (Path(config) / relative[len(".config/"):]).is_dir()
        return (home / relative).is_dir()

    return {code: name for code, name in BROWSERS.items() if any(map(found, _LINUX[code]))}
