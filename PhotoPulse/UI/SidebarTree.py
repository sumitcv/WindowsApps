"""Left sidebar: watched drives as cards (online / offline badge, drive
health bar, media count, lazy sub-folders, excludes) and compact Segregate
target buckets that accept tiles dragged from the grid."""
from __future__ import annotations

import os
import shutil
import time

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QInputDialog, QLabel,
    QListView, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QStyle, QStyledItemDelegate, QTreeView,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

import Actions
from DB import PhotoDB, WatchedFolder
from Scanner import isOnline, listSubdirs
from UI import Theme
from UI.ReviewTable import MIME_FILE_IDS

ROLE_TYPE = Qt.UserRole
ROLE_FOLDER_ID = Qt.UserRole + 1
ROLE_PATH = Qt.UserRole + 2
ROLE_BUCKET_ID = Qt.UserRole + 3
ROLE_ONLINE = Qt.UserRole + 4
ROLE_USAGE = Qt.UserRole + 5      # fraction of the drive in use (0-1) or None
ROLE_COUNT = Qt.UserRole + 6      # media files indexed (O(1) folder counters)
ROLE_SHORTCUT = Qt.UserRole + 7
TYPE_ALL, TYPE_FOLDER, TYPE_SUBDIR, TYPE_BUCKET, TYPE_PLACEHOLDER = "all", "folder", "subdir", "bucket", "placeholder"
CARD_HEIGHTS = {TYPE_FOLDER: 62, TYPE_ALL: 46, TYPE_BUCKET: 42}
USAGE_REFRESH_S = 60.0
CHEVRON_WIDTH = 26

_usageCache: dict[str, tuple[float, float | None]] = {}


def driveUsage(path: str) -> float | None:
    """Fraction of the drive holding *path* that is in use (cached for a minute; None when unreadable)."""
    now = time.monotonic()
    cached = _usageCache.get(path)
    if cached is not None and now - cached[0] < USAGE_REFRESH_S:
        return cached[1]
    try:
        usage = shutil.disk_usage(path)
        value = usage.used / usage.total if usage.total else None
    except OSError:
        value = None
    _usageCache[path] = (now, value)
    return value


def drawDriveGlyph(painter: QPainter, rect: QRect, online: bool | None) -> None:
    """Small hard-drive glyph: rounded body plus an activity LED."""
    body = QRectF(rect.left(), rect.center().y() - 6, 16, 12)
    painter.setPen(QPen(Theme.color("textMuted"), 1.4))
    painter.setBrush(Qt.NoBrush)
    painter.drawRoundedRect(body, 2.5, 2.5)
    painter.drawLine(int(body.left() + 3), int(body.center().y() + 2), int(body.right() - 6), int(body.center().y() + 2))
    if online is not None:
        painter.setPen(Qt.NoPen)
        painter.setBrush(Theme.color("good" if online else "danger"))
        painter.drawEllipse(QPoint(int(body.right() - 3), int(body.center().y() + 2)), 2, 2)
        painter.setBrush(Qt.NoBrush)


def drawPill(painter: QPainter, right: int, centerY: int, text: str, token: str, font: QFont) -> int:
    """Rounded status pill ending at x=*right*; returns its left edge."""
    painter.setFont(font)
    width = painter.fontMetrics().horizontalAdvance(text) + 14
    pill = QRectF(right - width, centerY - 9, width, 18)
    painter.setPen(Qt.NoPen)
    painter.setBrush(Theme.color(token, 40))
    painter.drawRoundedRect(pill, 9, 9)
    painter.setPen(Theme.color(token))
    painter.drawText(pill, Qt.AlignCenter, text)
    painter.setBrush(Qt.NoBrush)
    return int(pill.left())


class SidebarCardDelegate(QStyledItemDelegate):
    """Paints watched drives and buckets as rounded cards; sub-folders as plain rows."""

    def __init__(self, tree: QTreeWidget):
        super().__init__(tree)
        self.tree = tree
        self.dropRow: int | None = None  # bucket row highlighted while tiles hover over it

    def sizeHint(self, option, index) -> QSize:
        return QSize(max(120, option.rect.width()), CARD_HEIGHTS.get(index.data(ROLE_TYPE), 26))

    def paint(self, painter: QPainter, option, index) -> None:
        kind = index.data(ROLE_TYPE)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        font = QFont(option.font)
        text = index.data(Qt.DisplayRole) or ""
        if kind in (TYPE_SUBDIR, TYPE_PLACEHOLDER, None):
            rect = QRectF(option.rect.adjusted(0, 1, -8, -1))
            if selected or hovered:
                painter.setPen(Qt.NoPen)
                painter.setBrush(Theme.color("accentSoft" if selected else "cardHover"))
                painter.drawRoundedRect(rect, 6, 6)
            painter.setFont(font)
            painter.setPen(Theme.color("textStrong" if selected else "text" if kind else "textFaint"))
            textRect = rect.adjusted(8, 0, -4, 0).toRect()
            painter.drawText(textRect, Qt.AlignVCenter | Qt.AlignLeft,
                             painter.fontMetrics().elidedText(text, Qt.ElideMiddle, textRect.width()))
            painter.restore()
            return

        card = QRectF(option.rect.adjusted(2, 3, -8, -3))
        dropTarget = kind == TYPE_BUCKET and self.dropRow == index.row()
        painter.setBrush(Theme.color("accentSoft" if selected or dropTarget else "cardHover" if hovered else "card"))
        pen = QPen(Theme.color("accent" if selected or dropTarget else "borderStrong" if hovered else "border"), 1)
        if kind == TYPE_BUCKET and not dropTarget:
            pen.setStyle(Qt.DashLine)
        painter.setPen(pen)
        painter.drawRoundedRect(card.adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)
        small = QFont(font)
        small.setPointSizeF(max(7.5, font.pointSizeF() - 1.5))
        inner = card.toRect().adjusted(12, 0, -10, 0)

        if kind == TYPE_BUCKET:
            online = bool(index.data(ROLE_ONLINE))
            shortcut = index.data(ROLE_SHORTCUT) or ""
            painter.setFont(small)
            right = inner.right()
            if shortcut:
                painter.setPen(Theme.color("textFaint"))
                width = painter.fontMetrics().horizontalAdvance(shortcut)
                painter.drawText(QRect(right - width, inner.top(), width, inner.height()), Qt.AlignVCenter, shortcut)
                right -= width + 8
            painter.setFont(font)
            painter.setPen(Theme.color("textMuted" if online else "textFaint"))
            painter.drawText(QRect(inner.left(), inner.top(), 16, inner.height()), Qt.AlignVCenter, "→")
            label = f"Drop to {index.data(ROLE_PATH)}" + ("" if online else "  (offline)")
            textRect = QRect(inner.left() + 20, inner.top(), right - inner.left() - 20, inner.height())
            painter.setPen(Theme.color("text" if online else "textFaint"))
            painter.drawText(textRect, Qt.AlignVCenter | Qt.AlignLeft,
                             painter.fontMetrics().elidedText(label, Qt.ElideMiddle, textRect.width()))
            painter.restore()
            return

        online = index.data(ROLE_ONLINE)
        firstLine = QRect(inner.left(), int(card.top()) + (8 if kind == TYPE_FOLDER else 0), inner.width(),
                          22 if kind == TYPE_FOLDER else int(card.height()))
        drawDriveGlyph(painter, QRect(firstLine.left(), firstLine.top(), 16, firstLine.height()),
                       online if kind == TYPE_FOLDER else None)
        right = firstLine.right()
        if kind == TYPE_FOLDER and self.tree.itemFromIndex(index).childCount():
            painter.setFont(font)
            painter.setPen(Theme.color("textMuted"))
            chevron = "▾" if self.tree.isExpanded(index) else "▸"
            painter.drawText(QRect(right - 12, firstLine.top(), 12, firstLine.height()), Qt.AlignCenter, chevron)
            right -= 18
        if kind == TYPE_FOLDER and not online:
            right = drawPill(painter, right, firstLine.center().y(), "Offline", "danger", small) - 6
        else:
            count = index.data(ROLE_COUNT)
            if count is not None:
                painter.setFont(small)
                painter.setPen(Theme.color("textMuted"))
                countText = f"{count:,}"
                width = painter.fontMetrics().horizontalAdvance(countText)
                painter.drawText(QRect(right - width, firstLine.top(), width, firstLine.height()), Qt.AlignVCenter, countText)
                right -= width + 8
            if kind == TYPE_FOLDER:
                right = drawPill(painter, right, firstLine.center().y(), "Online", "good", small) - 6
        nameFont = QFont(font)
        nameFont.setWeight(QFont.DemiBold)
        painter.setFont(nameFont)
        painter.setPen(Theme.color("textStrong" if selected else "text"))
        nameRect = QRect(firstLine.left() + 24, firstLine.top(), right - firstLine.left() - 24, firstLine.height())
        painter.drawText(nameRect, Qt.AlignVCenter | Qt.AlignLeft,
                         painter.fontMetrics().elidedText(text, Qt.ElideMiddle, nameRect.width()))

        if kind == TYPE_FOLDER:
            usage = index.data(ROLE_USAGE)
            barTop = firstLine.bottom() + 9
            if online and usage is not None:
                labelText = f"{usage * 100:.0f}%"
                painter.setFont(small)
                labelWidth = painter.fontMetrics().horizontalAdvance("100%") + 4
                bar = QRectF(inner.left(), barTop, inner.width() - labelWidth - 6, 5)
                painter.setPen(Qt.NoPen)
                painter.setBrush(Theme.color("border"))
                painter.drawRoundedRect(bar, 2.5, 2.5)
                token = "danger" if usage >= 0.95 else "warn" if usage >= 0.85 else "good"
                painter.setBrush(Theme.color(token))
                painter.drawRoundedRect(QRectF(bar.left(), bar.top(), max(5.0, bar.width() * usage), bar.height()), 2.5, 2.5)
                painter.setPen(Theme.color("textMuted"))
                painter.drawText(QRect(int(bar.right()) + 6, int(bar.top()) - 6, labelWidth, 16),
                                 Qt.AlignVCenter | Qt.AlignRight, labelText)
            else:
                painter.setFont(small)
                painter.setPen(Theme.color("textFaint"))
                painter.drawText(QRect(inner.left(), barTop - 6, inner.width(), 16), Qt.AlignVCenter | Qt.AlignLeft,
                                 "Drive not connected" if not online else "Drive usage unavailable")
        painter.restore()


class FolderOptionsDialog(QDialog):
    """Edit include-subfolders flag and exclude patterns for a watched folder."""

    def __init__(self, folder: WatchedFolder, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Folder options — {folder.path}")
        self.resize(520, 360)
        layout = QVBoxLayout(self)
        self.subfolders = QCheckBox("Include subfolders")
        self.subfolders.setChecked(folder.includeSubfolders)
        layout.addWidget(self.subfolders)
        hint = QLabel("Excludes — one per line. Name globs (e.g. *.tmp, node_modules, .thumbnails) "
                      "or absolute paths (e.g. D:\\Photos\\Raw\\Backup).")
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.excludes = QPlainTextEdit("\n".join(folder.excludes))
        layout.addWidget(self.excludes, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> tuple[bool, list[str]]:
        lines = [ln.strip() for ln in self.excludes.toPlainText().splitlines() if ln.strip()]
        return self.subfolders.isChecked(), lines


class FolderTree(QTreeWidget):
    """Watched-folder tree that also accepts folders dropped from Explorer."""

    foldersDropped = Signal(list)
    deletePressed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DropOnly)

    @staticmethod
    def droppedFolders(event) -> list[str]:
        mime = event.mimeData()
        if not mime.hasUrls():
            return []
        return [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and os.path.isdir(u.toLocalFile())]

    def dragEnterEvent(self, event) -> None:
        if self.droppedFolders(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if self.droppedFolders(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        folders = self.droppedFolders(event)
        if folders:
            event.acceptProposedAction()
            self.foldersDropped.emit(folders)
        else:
            event.ignore()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Delete:
            self.deletePressed.emit()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:
        """A click on a drive card's chevron expands / collapses its sub-folders."""
        pos = event.position().toPoint()
        item = self.itemAt(pos)
        if item is not None and item.data(0, ROLE_TYPE) == TYPE_FOLDER and item.childCount():
            rect = self.visualItemRect(item)
            if pos.x() >= rect.right() - CHEVRON_WIDTH - 8 and pos.y() <= rect.top() + 34:
                item.setExpanded(not item.isExpanded())
                return
        super().mousePressEvent(event)


class BucketTree(QTreeWidget):
    """Segregate buckets: tiles dragged from the grid / lists and dropped on a bucket are moved there."""

    filesDropped = Signal(str, list)  # bucket path, file ids

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DropOnly)
        self.setDropIndicatorShown(False)

    @staticmethod
    def droppedIds(event) -> list[int]:
        mime = event.mimeData()
        if not mime.hasFormat(MIME_FILE_IDS):
            return []
        raw = bytes(mime.data(MIME_FILE_IDS)).decode("ascii", "ignore")
        return [int(part) for part in raw.split(",") if part.strip().isdigit()]

    def setDropRow(self, row: int | None) -> None:
        delegate = self.itemDelegate()
        if isinstance(delegate, SidebarCardDelegate) and delegate.dropRow != row:
            delegate.dropRow = row
            self.viewport().update()

    def dragEnterEvent(self, event) -> None:
        if self.droppedIds(event):
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        item = self.itemAt(event.position().toPoint())
        if item is not None and self.droppedIds(event):
            self.setDropRow(self.indexOfTopLevelItem(item))
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            self.setDropRow(None)
            event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self.setDropRow(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        item = self.itemAt(event.position().toPoint())
        ids = self.droppedIds(event)
        self.setDropRow(None)
        if item is None or not ids:
            event.ignore()
            return
        event.setDropAction(Qt.CopyAction)  # the source keeps its rows; the window performs (and audits) the move
        event.accept()
        self.filesDropped.emit(item.data(0, ROLE_PATH), ids)


def pickFolders(parent, title: str) -> list[str]:
    """Directory picker that allows selecting several folders at once (Ctrl / Shift click)."""
    dialog = QFileDialog(parent, title)
    dialog.setFileMode(QFileDialog.Directory)
    dialog.setOption(QFileDialog.ShowDirsOnly, True)
    dialog.setOption(QFileDialog.DontUseNativeDialog, True)  # the native Windows picker allows only one folder
    for view in dialog.findChildren(QListView) + dialog.findChildren(QTreeView):
        view.setSelectionMode(QAbstractItemView.ExtendedSelection)
    dialog.setLabelText(QFileDialog.Accept, "Add folders")
    if dialog.exec() != QDialog.Accepted:
        return []
    chosen = [os.path.normpath(p) for p in dialog.selectedFiles() if os.path.isdir(p)]
    current = os.path.normpath(dialog.directory().absolutePath())
    if len(chosen) > 1 and current in chosen:
        chosen.remove(current)  # Qt adds the browsed-into parent when several children are picked
    return list(dict.fromkeys(chosen))


class SidebarTree(QWidget):
    scopeSelected = Signal(object, object)   # folderId | None, dirPath | None
    foldersChanged = Signal()                # add / remove / options -> caller rescans
    rescanRequested = Signal(object)         # folderId | None (all)
    bucketsChanged = Signal()
    filesDroppedOnBucket = Signal(str, list)  # bucket path, file ids

    def __init__(self, db: PhotoDB, parent=None):
        super().__init__(parent)
        self.db = db
        self.setObjectName("SidebarPanel")
        self.setMinimumWidth(220)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 4, 4, 6)
        layout.setSpacing(2)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 4, 0)
        title = QLabel("WATCHED DRIVES")
        title.setObjectName("SectionTitle")
        header.addWidget(title)
        header.addStretch(1)
        addButton = QPushButton("＋")
        addButton.setObjectName("Flat")
        addButton.setToolTip("Watch folders on any drive — Ctrl/Shift-click to pick several, or drag folders here")
        addButton.clicked.connect(self.addFolder)
        header.addWidget(addButton)
        removeButton = QPushButton("−")
        removeButton.setObjectName("Flat")
        removeButton.setToolTip("Stop watching the selected folder(s). Files on disk are not touched. (Del)")
        removeButton.clicked.connect(self.removeSelectedFolders)
        header.addWidget(removeButton)
        layout.addLayout(header)

        self.tree = FolderTree()
        self.tree.setObjectName("DriveTree")
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.foldersDropped.connect(self.addFolders)
        self.tree.deletePressed.connect(self.removeSelectedFolders)
        self.tree.setHeaderHidden(True)
        self.tree.setRootIsDecorated(False)
        self.tree.setIndentation(16)
        self.tree.setMouseTracking(True)
        self.tree.setItemDelegate(SidebarCardDelegate(self.tree))
        self.tree.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.showFolderMenu)
        self.tree.itemExpanded.connect(self.populateChildren)
        self.tree.currentItemChanged.connect(self.onCurrentChanged)
        self.tree.setToolTip("")
        layout.addWidget(self.tree, 3)

        bucketHeader = QHBoxLayout()
        bucketHeader.setContentsMargins(0, 6, 4, 0)
        bucketTitle = QLabel("TARGET BUCKETS")
        bucketTitle.setObjectName("SectionTitle")
        bucketHeader.addWidget(bucketTitle)
        bucketHeader.addStretch(1)
        addBucketButton = QPushButton("＋")
        addBucketButton.setObjectName("Flat")
        addBucketButton.setToolTip("Add a Segregate target (folder on any drive). Drop tiles on it to move them.")
        addBucketButton.clicked.connect(self.addBucket)
        bucketHeader.addWidget(addBucketButton)
        layout.addLayout(bucketHeader)

        self.bucketTree = BucketTree()
        self.bucketTree.setObjectName("BucketTree")
        self.bucketTree.setHeaderHidden(True)
        self.bucketTree.setRootIsDecorated(False)
        self.bucketTree.setIndentation(0)
        self.bucketTree.setMouseTracking(True)
        self.bucketTree.setItemDelegate(SidebarCardDelegate(self.bucketTree))
        self.bucketTree.filesDropped.connect(self.filesDroppedOnBucket)
        self.bucketTree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.bucketTree.customContextMenuRequested.connect(self.showBucketMenu)
        layout.addWidget(self.bucketTree, 1)
        self.reload()

    # ----------------------------------------------------------------- build
    def reload(self) -> None:
        current = self.currentScope()
        self.tree.blockSignals(True)
        self.tree.clear()
        allItem = QTreeWidgetItem(["All watched folders"])
        allItem.setData(0, ROLE_TYPE, TYPE_ALL)
        allItem.setData(0, ROLE_COUNT, self.db.allCounts().mediaCount)
        self.tree.addTopLevelItem(allItem)
        for folder in self.db.watchedFolders():
            item = QTreeWidgetItem([folder.displayName])
            item.setData(0, ROLE_TYPE, TYPE_FOLDER)
            item.setData(0, ROLE_FOLDER_ID, folder.id)
            item.setData(0, ROLE_PATH, folder.path)
            self.applyBadge(item, folder.path)
            if folder.includeSubfolders:
                self.addPlaceholder(item)
            self.tree.addTopLevelItem(item)
        self.tree.blockSignals(False)
        self.selectScope(*current)
        self.reloadBuckets()

    def reloadBuckets(self) -> None:
        self.bucketTree.clear()
        for index, bucket in enumerate(self.db.buckets(), start=1):
            online = isOnline(bucket.path) or isOnline(os.path.dirname(bucket.path))
            item = QTreeWidgetItem([bucket.name])
            item.setToolTip(0, f"{bucket.name}\n{bucket.path}\n{'online' if online else 'OFFLINE'}"
                               "\nDrop tiles here to move them" + (f"\nShortcut: Ctrl+{index}" if index <= 9 else ""))
            item.setData(0, ROLE_ONLINE, online)
            item.setData(0, ROLE_SHORTCUT, f"Ctrl+{index}" if index <= 9 else "")
            item.setData(0, ROLE_TYPE, TYPE_BUCKET)
            item.setData(0, ROLE_BUCKET_ID, bucket.id)
            item.setData(0, ROLE_PATH, bucket.path)
            self.bucketTree.addTopLevelItem(item)

    def addPlaceholder(self, item: QTreeWidgetItem) -> None:
        placeholder = QTreeWidgetItem(["…"])
        placeholder.setData(0, ROLE_TYPE, TYPE_PLACEHOLDER)
        placeholder.setFlags(Qt.NoItemFlags)
        item.addChild(placeholder)

    def applyBadge(self, item: QTreeWidgetItem, path: str) -> None:
        """Online state, drive health (used %) and the O(1) media count for a drive card."""
        online = isOnline(path)
        usage = driveUsage(path) if online else None
        item.setData(0, ROLE_ONLINE, online)
        item.setData(0, ROLE_USAGE, usage)
        item.setData(0, ROLE_COUNT, self.db.folderCounts(item.data(0, ROLE_FOLDER_ID)).mediaCount)
        health = f"\nDrive {usage * 100:.0f}% used" if usage is not None else ""
        item.setToolTip(0, f"{path}\n{'online' if online else 'OFFLINE — drive not connected'}{health}")

    def refreshBadges(self) -> None:
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if item.data(0, ROLE_TYPE) == TYPE_FOLDER:
                self.applyBadge(item, item.data(0, ROLE_PATH))
            elif item.data(0, ROLE_TYPE) == TYPE_ALL:
                item.setData(0, ROLE_COUNT, self.db.allCounts().mediaCount)
        for i in range(self.bucketTree.topLevelItemCount()):
            item = self.bucketTree.topLevelItem(i)
            path = item.data(0, ROLE_PATH)
            item.setData(0, ROLE_ONLINE, isOnline(path) or isOnline(os.path.dirname(path)))

    def populateChildren(self, item: QTreeWidgetItem) -> None:
        if item.childCount() != 1 or item.child(0).data(0, ROLE_TYPE) != TYPE_PLACEHOLDER:
            return
        item.takeChildren()
        folderId = item.data(0, ROLE_FOLDER_ID)
        folder = self.db.watchedFolder(folderId)
        excludes = folder.excludes if folder else []
        from Scanner import isExcluded
        for sub in listSubdirs(item.data(0, ROLE_PATH)):
            name = os.path.basename(sub)
            if isExcluded(sub, name, excludes):
                continue
            child = QTreeWidgetItem([name])
            child.setData(0, ROLE_TYPE, TYPE_SUBDIR)
            child.setData(0, ROLE_FOLDER_ID, folderId)
            child.setData(0, ROLE_PATH, sub)
            self.addPlaceholder(child)
            item.addChild(child)

    # ------------------------------------------------------------- selection
    def currentScope(self) -> tuple[int | None, str | None]:
        item = self.tree.currentItem() if hasattr(self, "tree") else None
        if item is None or item.data(0, ROLE_TYPE) in (TYPE_ALL, None):
            return None, None
        return item.data(0, ROLE_FOLDER_ID), item.data(0, ROLE_PATH)

    def onCurrentChanged(self, current: QTreeWidgetItem, _previous) -> None:
        if current is None:
            return
        kind = current.data(0, ROLE_TYPE)
        if kind == TYPE_ALL:
            self.scopeSelected.emit(None, None)
        elif kind in (TYPE_FOLDER, TYPE_SUBDIR):
            self.scopeSelected.emit(current.data(0, ROLE_FOLDER_ID), current.data(0, ROLE_PATH))

    def selectScope(self, folderId: int | None, path: str | None) -> None:
        """Select (expanding as needed) the item for folderId/path; used by breadcrumb clicks."""
        if folderId is None:
            self.tree.setCurrentItem(self.tree.topLevelItem(0))
            return
        root = None
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if item.data(0, ROLE_FOLDER_ID) == folderId and item.data(0, ROLE_TYPE) == TYPE_FOLDER:
                root = item
                break
        if root is None:
            self.tree.setCurrentItem(self.tree.topLevelItem(0))
            return
        target = os.path.normcase(os.path.normpath(path or root.data(0, ROLE_PATH)))
        item = root
        while os.path.normcase(os.path.normpath(item.data(0, ROLE_PATH))) != target:
            self.populateChildren(item)
            item.setExpanded(True)
            nextItem = None
            for c in range(item.childCount()):
                child = item.child(c)
                childPath = child.data(0, ROLE_PATH)
                if not childPath:
                    continue
                key = os.path.normcase(os.path.normpath(childPath))
                if target == key or target.startswith(key + os.sep):
                    nextItem = child
                    break
            if nextItem is None:
                break
            item = nextItem
        self.tree.setCurrentItem(item)

    # --------------------------------------------------------------- folders
    def addFolder(self) -> None:
        self.addFolders(pickFolders(self, "Watch folders — Ctrl/Shift-click to pick several"))

    def addFolders(self, paths: list[str]) -> int:
        """Watch several folders at once; returns how many were new."""
        known = {os.path.normcase(f.path) for f in self.db.watchedFolders()}
        added = 0
        for path in paths:
            if os.path.isdir(path) and os.path.normcase(os.path.normpath(path)) not in known:
                self.db.addWatchedFolder(path)
                known.add(os.path.normcase(os.path.normpath(path)))
                added += 1
        if added:
            self.reload()
            self.foldersChanged.emit()
        return added

    def selectedFolderIds(self) -> list[int]:
        return [item.data(0, ROLE_FOLDER_ID) for item in self.tree.selectedItems()
                if item.data(0, ROLE_TYPE) == TYPE_FOLDER]

    def removeSelectedFolders(self) -> None:
        folderIds = self.selectedFolderIds()
        if not folderIds:
            QMessageBox.information(self, "Remove folders",
                                    "Select one or more watched folders (the top-level entries) first.")
            return
        names = "\n".join(f.path for f in self.db.watchedFolders() if f.id in folderIds)
        answer = QMessageBox.question(
            self, "Remove folders",
            f"Stop watching {len(folderIds)} folder(s)?\n\n{names}\n\nFiles on disk are NOT touched; only the "
            "library entries and triage marks for these folders are removed.")
        if answer == QMessageBox.Yes:
            self.removeFolders(folderIds)

    def removeFolders(self, folderIds: list[int]) -> None:
        for folderId in folderIds:
            self.db.removeWatchedFolder(folderId)
        self.reload()
        self.foldersChanged.emit()

    def showFolderMenu(self, pos) -> None:
        item = self.tree.itemAt(pos)
        menu = QMenu(self)
        if item is None or item.data(0, ROLE_TYPE) == TYPE_ALL:
            menu.addAction("Add folders…", self.addFolder)
            menu.addAction("Rescan all", lambda: self.rescanRequested.emit(None))
            menu.exec(self.tree.viewport().mapToGlobal(pos))
            return
        path = item.data(0, ROLE_PATH)
        folderId = item.data(0, ROLE_FOLDER_ID)
        menu.addAction("Open in Explorer", lambda: Actions.openInExplorer(path))
        if item.data(0, ROLE_TYPE) == TYPE_FOLDER:
            menu.addAction("Rescan", lambda: self.rescanRequested.emit(folderId))
            menu.addAction("Rename label…", lambda: self.renameFolder(folderId))
            menu.addAction("Subfolders && excludes…", lambda: self.editFolderOptions(folderId))
            menu.addSeparator()
            if len(self.selectedFolderIds()) > 1:
                menu.addAction(f"Remove {len(self.selectedFolderIds())} selected folders", self.removeSelectedFolders)
            else:
                menu.addAction("Remove from library", lambda: self.removeFolder(folderId))
        else:
            menu.addAction("Exclude this subfolder", lambda: self.excludePath(folderId, path))
            menu.addAction("Use as target bucket", lambda: self.addBucketPath(path))
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def renameFolder(self, folderId: int) -> None:
        folder = self.db.watchedFolder(folderId)
        if folder is None:
            return
        label, ok = QInputDialog.getText(self, "Label", "Display label (blank = path):", text=folder.label)
        if ok:
            self.db.updateWatchedFolder(folderId, label=label.strip())
            self.reload()

    def editFolderOptions(self, folderId: int) -> None:
        folder = self.db.watchedFolder(folderId)
        if folder is None:
            return
        dialog = FolderOptionsDialog(folder, self)
        if dialog.exec() == QDialog.Accepted:
            includeSubfolders, excludes = dialog.values()
            self.db.updateWatchedFolder(folderId, includeSubfolders=includeSubfolders, excludes=excludes)
            self.reload()
            self.foldersChanged.emit()

    def excludePath(self, folderId: int, path: str) -> None:
        folder = self.db.watchedFolder(folderId)
        if folder is None:
            return
        self.db.updateWatchedFolder(folderId, excludes=[*folder.excludes, path])
        self.reload()
        self.foldersChanged.emit()

    def removeFolder(self, folderId: int) -> None:
        folder = self.db.watchedFolder(folderId)
        if folder is None:
            return
        answer = QMessageBox.question(
            self, "Remove folder",
            f"Stop watching {folder.path}?\n\nFiles on disk are NOT touched; only the library entries and "
            "triage marks for this folder are removed.")
        if answer == QMessageBox.Yes:
            self.removeFolders([folderId])

    # --------------------------------------------------------------- buckets
    def addBucket(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Target bucket folder")
        if path:
            self.addBucketPath(path)

    def addBucketPath(self, path: str) -> None:
        name, ok = QInputDialog.getText(self, "Bucket name", "Name:", text=os.path.basename(path) or path)
        if ok:
            self.db.addBucket(name.strip() or path, path)
            self.reloadBuckets()
            self.bucketsChanged.emit()

    def showBucketMenu(self, pos) -> None:
        item = self.bucketTree.itemAt(pos)
        menu = QMenu(self)
        menu.addAction("Add bucket…", self.addBucket)
        if item is not None:
            bucketId = item.data(0, ROLE_BUCKET_ID)
            path = item.data(0, ROLE_PATH)
            menu.addAction("Open in Explorer", lambda: Actions.openInExplorer(path))
            menu.addSeparator()
            menu.addAction("Remove bucket", lambda: self.removeBucket(bucketId))
        menu.exec(self.bucketTree.viewport().mapToGlobal(pos))

    def removeBucket(self, bucketId: int) -> None:
        self.db.removeBucket(bucketId)
        self.reloadBuckets()
        self.bucketsChanged.emit()
