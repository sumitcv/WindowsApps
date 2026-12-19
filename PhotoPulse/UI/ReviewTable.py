"""Virtualized file model plus the Details, Compact and List views.

The model only holds the ordered list of file ids for the current scope;
row data is fetched from SQLite in pages on demand and kept in a small page
LRU, so scrolling a million-file library stays smooth and memory-flat.
"""
from __future__ import annotations

import os
from collections import OrderedDict

from PySide6.QtCore import QAbstractTableModel, QMimeData, QModelIndex, QRect, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QFont, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QHeaderView, QListView, QStyle, QStyledItemDelegate, QTableView,
)

from Actions import formatBytes, formatExactBytes, formatTime
from DB import STATUS_DELETE, STATUS_KEEP, FileRow, PhotoDB
from UI import Theme

ROLE_FILE_ID = Qt.UserRole + 10
ROLE_ROW = Qt.UserRole + 11
PAGE_SIZE = 500
MAX_PAGES = 60

COLUMNS = [
    ("name", "Name", 320), ("status", "Status", 90), ("starred", "★", 34), ("kind", "Kind", 64),
    ("ext", "Type", 60), ("size", "Size", 96), ("sizeExact", "Size (bytes)", 130), ("mtime", "Modified", 150),
    ("dims", "Dimensions", 100), ("folder", "Folder", 300), ("sha256", "SHA-256", 140), ("dupGroup", "Dup", 50),
]
COLUMN_KEYS = [c[0] for c in COLUMNS]
COMPACT_COLUMNS = {"name", "status", "starred", "sizeExact"}
SORT_KEY_FOR_COLUMN = {"sizeExact": "size", "dupGroup": "name"}
STATUS_COLORS = {STATUS_KEEP: QColor("#22C55E"), STATUS_DELETE: QColor("#EF4444")}  # readable on light and dark
MIME_FILE_IDS = "application/x-photopulse-file-ids"  # internal drag payload (drop on a Segregate bucket = move)
STATUS_LABELS = {"unreviewed": "—", STATUS_KEEP: "Keep", STATUS_DELETE: "Delete"}


class FileTableModel(QAbstractTableModel):
    sortRequested = Signal(str, bool)  # sort key, descending

    def __init__(self, db: PhotoDB, parent=None):
        super().__init__(parent)
        self.db = db
        self.ids: list[int] = []
        self.idToRow: dict[int, int] = {}
        self.pages: OrderedDict[int, dict[int, FileRow]] = OrderedDict()
        self.boldFont = QFont()
        self.boldFont.setBold(True)

    # ----------------------------------------------------------------- data
    def setIds(self, ids: list[int]) -> None:
        self.beginResetModel()
        self.ids = ids
        self.idToRow = {fileId: row for row, fileId in enumerate(ids)}
        self.pages.clear()
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.ids)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(COLUMNS)

    def fileId(self, row: int) -> int | None:
        return self.ids[row] if 0 <= row < len(self.ids) else None

    def rowAt(self, row: int) -> FileRow | None:
        if not 0 <= row < len(self.ids):
            return None
        pageIndex = row // PAGE_SIZE
        page = self.pages.get(pageIndex)
        if page is None:
            start = pageIndex * PAGE_SIZE
            page = self.db.getRows(self.ids[start:start + PAGE_SIZE])
            self.pages[pageIndex] = page
            while len(self.pages) > MAX_PAGES:
                self.pages.popitem(last=False)
        else:
            self.pages.move_to_end(pageIndex)
        return page.get(self.ids[row])

    def rowForId(self, fileId: int) -> int | None:
        return self.idToRow.get(fileId)

    # ------------------------------------------------ viewer navigation model
    def neighborIds(self, fileId: int) -> tuple[int | None, int | None]:
        """(previous id, next id) around *fileId* in the active filter/sort/scope order; O(1)."""
        row = self.idToRow.get(fileId)
        if row is None:
            return None, None
        prevId = self.ids[row - 1] if row > 0 else None
        nextId = self.ids[row + 1] if row + 1 < len(self.ids) else None
        return prevId, nextId

    def stepFrom(self, fileId: int | None, delta: int, fallbackRow: int = 0) -> int | None:
        """Id *delta* steps from *fileId*. If that file just left the list (e.g. X in All), start from the
        row it used to occupy, so navigation continues seamlessly from where the user was."""
        if not self.ids:
            return None
        row = self.idToRow.get(fileId) if fileId is not None else None
        if row is None:
            row = min(max(fallbackRow, 0), len(self.ids) - 1)
            delta = min(delta, 0) if delta < 0 else max(delta - 1, 0)
        target = min(max(row + delta, 0), len(self.ids) - 1)
        return self.ids[target]

    def refreshIds(self, ids) -> None:
        """Re-read rows for ids after a status/star change and repaint them."""
        rows = sorted(r for r in (self.idToRow.get(i) for i in ids) if r is not None)
        for pageIndex in {r // PAGE_SIZE for r in rows}:
            self.pages.pop(pageIndex, None)
        if rows:
            self.dataChanged.emit(self.index(rows[0], 0), self.index(rows[-1], len(COLUMNS) - 1))

    def removeIds(self, ids) -> None:
        """Remove rows in place (contiguous blocks, bottom-up) so scroll position and selection survive."""
        rows = sorted((r for r in (self.idToRow.get(i) for i in set(ids)) if r is not None), reverse=True)
        if not rows:
            return
        blocks: list[list[int]] = []
        for row in rows:
            if blocks and blocks[-1][0] == row + 1:
                blocks[-1][0] = row
            else:
                blocks.append([row, row])
        for start, end in blocks:
            self.beginRemoveRows(QModelIndex(), start, end)
            del self.ids[start:end + 1]
            self.endRemoveRows()
        self.idToRow = {fileId: row for row, fileId in enumerate(self.ids)}
        self.pages.clear()

    # ------------------------------------------------------- drag to other apps
    def mimeTypes(self) -> list[str]:
        return ["text/uri-list", MIME_FILE_IDS]

    def mimeData(self, indexes) -> QMimeData:
        """File URLs for the dragged rows, so Explorer / chat apps / editors receive real files (copy)."""
        mime = QMimeData()
        urls, ids = [], []
        for row in sorted({i.row() for i in indexes}):
            fileRow = self.rowAt(row)
            if fileRow is not None and os.path.exists(fileRow.path):
                urls.append(QUrl.fromLocalFile(fileRow.path))
                ids.append(str(fileRow.id))
        mime.setUrls(urls)
        mime.setData(MIME_FILE_IDS, ",".join(ids).encode("ascii"))
        return mime

    def supportedDragActions(self):
        return Qt.CopyAction  # never let a drop target move files out from under the library

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self.rowAt(index.row())
        if row is None:
            return None
        if role == ROLE_ROW:
            return row
        if role == ROLE_FILE_ID:
            return row.id
        key = COLUMN_KEYS[index.column()]
        if role == Qt.DisplayRole:
            return self.displayText(row, key)
        if role == Qt.ToolTipRole and key in ("name", "folder"):
            return row.path
        if role == Qt.ForegroundRole:
            if key == "status":
                return STATUS_COLORS.get(row.status)
            if key == "starred" and row.starred:
                return Theme.color("star")
            if key in ("folder", "sha256", "mtime", "dupGroup"):
                return Theme.color("textMuted")
        if role == Qt.TextAlignmentRole and key in ("size", "sizeExact", "dims", "dupGroup"):
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.TextAlignmentRole and key == "starred":
            return int(Qt.AlignCenter)
        if role == Qt.FontRole and key == "status" and row.status != "unreviewed":
            return self.boldFont
        return None

    @staticmethod
    def displayText(row: FileRow, key: str) -> str:
        if key == "name":
            return row.name
        if key == "status":
            return STATUS_LABELS.get(row.status, row.status) if row.isMedia else "Other"
        if key == "starred":
            return "★" if row.starred else ""
        if key == "kind":
            return row.kind.capitalize()
        if key == "ext":
            return row.ext.lstrip(".").upper()
        if key == "size":
            return formatBytes(row.size)
        if key == "sizeExact":
            return formatExactBytes(row.size)
        if key == "mtime":
            return formatTime(row.mtime)
        if key == "dims":
            return f"{row.width} × {row.height}" if row.width and row.height else ""
        if key == "folder":
            return row.dirPath
        if key == "sha256":
            return (row.sha256 or "")[:16]
        if key == "dupGroup":
            return str(row.dupGroup) if row.dupGroup else ""
        return ""

    def headerData(self, section: int, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return COLUMNS[section][1]
        return None

    def sort(self, column: int, order=Qt.AscendingOrder) -> None:
        key = COLUMN_KEYS[column]
        self.sortRequested.emit(SORT_KEY_FOR_COLUMN.get(key, key), order == Qt.DescendingOrder)

    def flags(self, index: QModelIndex):
        return Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsDragEnabled if index.isValid() else Qt.NoItemFlags


def enableDragOut(view: QAbstractItemView) -> None:
    view.setDragEnabled(True)
    view.setDragDropMode(QAbstractItemView.DragOnly)
    view.setDefaultDropAction(Qt.CopyAction)


def configureTable(view: QTableView, rowHeight: int) -> None:
    enableDragOut(view)
    view.setSelectionBehavior(QAbstractItemView.SelectRows)
    view.setSelectionMode(QAbstractItemView.ExtendedSelection)
    view.setAlternatingRowColors(True)
    view.setShowGrid(False)
    view.setWordWrap(False)
    view.setTextElideMode(Qt.ElideMiddle)
    view.setSortingEnabled(True)
    view.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
    view.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
    view.verticalHeader().setVisible(False)
    view.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
    view.verticalHeader().setDefaultSectionSize(rowHeight)
    view.horizontalHeader().setHighlightSections(False)
    view.horizontalHeader().setSectionsMovable(True)
    view.horizontalHeader().setStretchLastSection(True)
    view.horizontalHeader().setSortIndicatorShown(True)
    view.setFocusPolicy(Qt.StrongFocus)


class DetailsView(QTableView):
    """All columns."""

    def __init__(self, model: FileTableModel, parent=None):
        super().__init__(parent)
        self.setModel(model)
        configureTable(self, 26)
        for col, (_, _, width) in enumerate(COLUMNS):
            self.setColumnWidth(col, width)
        self.horizontalHeader().setSortIndicator(0, Qt.AscendingOrder)


class CompactView(QTableView):
    """Dense rows with just name, status, star and exact size."""

    def __init__(self, model: FileTableModel, parent=None):
        super().__init__(parent)
        self.setModel(model)
        configureTable(self, 19)
        font = self.font()
        font.setPointSizeF(max(7.5, font.pointSizeF() - 1))
        self.setFont(font)
        for col, (key, _, width) in enumerate(COLUMNS):
            self.setColumnHidden(col, key not in COMPACT_COLUMNS)
            self.setColumnWidth(col, width if key != "name" else 460)
        self.horizontalHeader().setSortIndicator(0, Qt.AscendingOrder)


class ListItemDelegate(QStyledItemDelegate):
    """Name on the left, exact size right-aligned, status colour bar."""

    itemSize = QSize(330, 24)

    def sizeHint(self, option, index) -> QSize:
        return self.itemSize

    def paint(self, painter, option, index) -> None:
        row: FileRow | None = index.data(ROLE_ROW)
        painter.save()
        rect = option.rect
        if option.state & QStyle.State_Selected:
            painter.fillRect(rect, Theme.color("selection"))
        elif option.state & QStyle.State_MouseOver:
            painter.fillRect(rect, Theme.color("cardHover"))
        if row is not None:
            bar = STATUS_COLORS.get(row.status)
            if bar is not None:
                painter.fillRect(QRect(rect.left(), rect.top() + 4, 3, rect.height() - 8), bar)
            sizeText = formatExactBytes(row.size)
            metrics = option.fontMetrics
            sizeWidth = metrics.horizontalAdvance(sizeText) + 10
            nameRect = rect.adjusted(10, 0, -sizeWidth, 0)
            prefix = "★ " if row.starred else ""
            painter.setPen(QPen(Theme.color("text")))
            painter.drawText(nameRect, Qt.AlignVCenter | Qt.AlignLeft,
                             metrics.elidedText(prefix + row.name, Qt.ElideMiddle, nameRect.width()))
            painter.setPen(QPen(Theme.color("textMuted")))
            painter.drawText(rect.adjusted(0, 0, -8, 0), Qt.AlignVCenter | Qt.AlignRight, sizeText)
        painter.restore()


class ListModeView(QListView):
    """Explorer-style multi-column list, wrapping top-to-bottom."""

    def __init__(self, model: FileTableModel, parent=None):
        super().__init__(parent)
        self.setModel(model)
        self.setModelColumn(0)
        self.setViewMode(QListView.ListMode)
        self.setFlow(QListView.TopToBottom)
        self.setWrapping(True)
        self.setResizeMode(QListView.Adjust)
        self.setUniformItemSizes(True)
        self.setLayoutMode(QListView.Batched)
        self.setBatchSize(2000)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setItemDelegate(ListItemDelegate(self))
        enableDragOut(self)
        self.setMouseTracking(True)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setSpacing(1)

