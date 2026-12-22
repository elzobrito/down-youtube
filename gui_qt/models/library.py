"""Modelo incremental. As ações usam o ID persistido, nunca a posição da linha."""

from datetime import datetime, timezone

from PySide6.QtCore import QAbstractListModel, QModelIndex, Qt

PAGE_SIZE = 50
SOURCES = {"whisper": "Whisper", "caption_author": "Legenda do autor", "caption_auto": "Legenda automática"}


def number(n):
    return f"{int(n or 0):,}".replace(",", ".")


def duration(seconds):
    if seconds is None or seconds == "":
        return "—"
    minutes, s = divmod(max(0, int(seconds)), 60)
    hours, m = divmod(minutes, 60)
    return f"{hours}:{m:02}:{s:02}" if hours else f"{m:02}:{s:02}"


def local_date(value):
    """O SQLite grava created_at em UTC."""
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value or "")[:10]
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().strftime("%d/%m/%Y")


def source_name(kind):
    """De onde veio o texto, por extenso."""
    return SOURCES.get(kind or "whisper", kind)


def describe(item):
    date = local_date(item.get("created_at"))
    return (
        item.get("title") or "Sem título", item.get("channel") or "Sem canal",
        f"{number(item.get('word_count'))} palavras", date or "—",
        duration(item.get("duration")), (item.get("language_code") or "—").upper(),
        "Usada" if item.get("is_used") else "Não usada", source_name(item.get("source_kind")),
    )


class LibraryModel(QAbstractListModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.items = []
        self.total = 0
        self._rows = {}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.items)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.items):
            return None
        item = self.items[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return item
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole):
            return " · ".join(describe(item))
        return None

    def row(self, tid):
        return self._rows.get(tid)

    def item(self, tid):
        return self.items[self._rows[tid]] if tid in self._rows else None

    def update_item(self, tid, **changes):
        if tid in self._rows:
            row = self._rows[tid]
            self.items[row] = {**self.items[row], **changes}
            index = self.index(row)
            self.dataChanged.emit(index, index)

    def replace(self, items, total):
        self.beginResetModel()
        self.total = total
        self.items = list(items)
        self._rows = {item["id"]: row for row, item in enumerate(items)}
        self.endResetModel()

    def append(self, items):
        if not items:
            return
        first = len(self.items)
        self.beginInsertRows(QModelIndex(), first, first + len(items) - 1)
        for item in items:
            self._rows[item["id"]] = len(self.items)
            self.items.append(item)
        self.endInsertRows()
