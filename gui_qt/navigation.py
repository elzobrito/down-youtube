"""Registro da barra lateral. Uma fábrica recebe a janela e devolve um QWidget."""

from dataclasses import dataclass
from importlib import import_module
from typing import Callable

from PySide6.QtWidgets import QWidget


@dataclass(frozen=True)
class Page:
    name: str
    title: str
    icon: str
    factory: Callable[..., QWidget] | None = None
    footer: bool = False

    def create(self, window):
        if self.factory:
            return self.factory(window)
        # As telas previstas podem fornecer create_page(window) no próprio módulo.
        module = f"{__package__}.pages.{self.name}"
        try:
            page = import_module(module)
        except ModuleNotFoundError as exc:
            if exc.name not in (module, f"{__package__}.pages"):
                raise
            return None
        return page.create_page(window)


PAGES = (
    Page("new_transcription", "Nova transcrição", "download"),
    Page("convert", "Converter mídia", "convert"),
    Page("queue", "Fila", "queue"),
    Page("library", "Biblioteca", "library"),
    Page("history", "Histórico", "history"),
    Page("settings", "Configurações", "settings", footer=True),
)
