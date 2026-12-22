"""Linhas da Fila e do Histórico. As ações usam o ID persistido, nunca a posição."""

from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QAbstractListModel, QModelIndex, Qt


@dataclass(frozen=True)
class Row:
    id: Any
    title: str
    detail: str = ""
    state: str = ""
    level: str = "info"  # info | active | success | error | held
    date: str = ""
    movable: bool = False
    data: Any = None  # o registro de origem


class RowsModel(QAbstractListModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []
        self.total = 0
        self._at = {}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.rows):
            return None
        row = self.rows[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return row
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole):
            return " · ".join(part for part in (row.title, row.state, row.detail, row.date) if part)
        if role == Qt.ItemDataRole.ToolTipRole:
            return "\n".join(part for part in (row.title, row.detail) if part)
        return None

    def flags(self, index):
        flags = super().flags(index)
        if not index.isValid():
            return flags | Qt.ItemFlag.ItemIsDropEnabled
        return flags | Qt.ItemFlag.ItemIsDragEnabled if self.rows[index.row()].movable else flags

    def supportedDropActions(self):
        # "Mover" faria o Qt apagar as linhas arrastadas: quem reordena é o serviço.
        return Qt.DropAction.CopyAction

    def find(self, row_id):
        return self._at.get(row_id)

    def replace(self, rows, total=None):
        """Atualiza no lugar quando os itens são os mesmos. Devolve se a lista mudou de forma."""
        rows = list(rows)
        self.total = len(rows) if total is None else total
        if [row.id for row in rows] == [row.id for row in self.rows]:
            changed = [i for i, (new, old) in enumerate(zip(rows, self.rows)) if new != old]
            self.rows = rows
            for i in changed:
                self.dataChanged.emit(self.index(i), self.index(i))
            return False
        self.beginResetModel()
        self.rows = rows
        self._at = {row.id: i for i, row in enumerate(rows)}
        self.endResetModel()
        return True

    def append(self, rows):
        rows = [row for row in rows if row.id not in self._at]
        if rows:
            first = len(self.rows)
            self.beginInsertRows(QModelIndex(), first, first + len(rows) - 1)
            self._at.update((row.id, first + i) for i, row in enumerate(rows))
            self.rows += rows
            self.endInsertRows()
