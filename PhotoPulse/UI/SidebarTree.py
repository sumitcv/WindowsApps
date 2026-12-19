"""Left sidebar: watched folders across drives (with online badges, lazy
sub-folders, excludes) and Manual Segregation target buckets."""
from __future__ import annotations

import os

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QListView, QTreeView, QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QInputDialog, QLabel, QMenu,
    QMessageBox, QPlainTextEdit, QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

import Actions
from DB import PhotoDB, WatchedFolder
from Scanner import isOnline, listSubdirs

ROLE_TYPE = Qt.UserRole
ROLE_FOLDER_ID = Qt.UserRole + 1
ROLE_PATH = Qt.UserRole + 2
ROLE_BUCKET_ID = Qt.UserRole + 3
TYPE_ALL, TYPE_FOLDER, TYPE_SUBDIR, TYPE_BUCKET, TYPE_PLACEHOLDER = "all", "folder", "subdir", "bucket", "placeholder"


def dotIcon(color: str, ring: str | None = None) -> QIcon:
    pix = QPixmap(14, 14)
    pix.fill(Qt.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(QColor(ring or color))
    painter.setBrush(QColor(color))
    painter.drawEllipse(3, 3, 8, 8)
    painter.end()
    return QIcon(pix)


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

    def __init__(self, db: PhotoDB, parent=None):
        super().__init__(parent)
        self.db = db
        self.setObjectName("SidebarPanel")
        self.onlineIcon = dotIcon("#3ccf7a")
        self.offlineIcon = dotIcon("#e0505e")
        self.bucketIcon = dotIcon("#d9a440")
        self.allIcon = dotIcon("#4a7bd0")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        header = QHBoxLayout()
        header.setContentsMargins(0, 4, 8, 0)
        title = QLabel("WATCHED FOLDERS")
        title.setObjectName("SectionTitle")
        header.addWidget(title)
        header.addStretch(1)
        addButton = QPushButton("+ Add")
        addButton.setObjectName("Flat")
        addButton.setToolTip("Watch a folder (any drive)")
        addButton.clicked.connect(self.addFolder)
        header.addWidget(addButton)
        removeButton = QPushButton("− Remove")
        removeButton.setObjectName("Flat")
        removeButton.setToolTip("Stop watching the selected folder(s). Files on disk are not touched. (Del)")
        removeButton.clicked.connect(self.removeSelectedFolders)
        header.addWidget(removeButton)
        layout.addLayout(header)
        hint = QLabel("Tip: select several folders with Ctrl, or drag folders here from Explorer")
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        hint.setContentsMargins(10, 0, 10, 4)
        layout.addWidget(hint)

        self.tree = FolderTree()
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.foldersDropped.connect(self.addFolders)
        self.tree.deletePressed.connect(self.removeSelectedFolders)
        self.tree.setHeaderHidden(True)
        self.tree.setIconSize(QSize(14, 14))
        self.tree.setUniformRowHeights(True)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.showFolderMenu)
        self.tree.itemExpanded.connect(self.populateChildren)
        self.tree.currentItemChanged.connect(self.onCurrentChanged)
        layout.addWidget(self.tree, 3)

        bucketHeader = QHBoxLayout()
        bucketHeader.setContentsMargins(0, 4, 8, 0)
        bucketTitle = QLabel("TARGET BUCKETS")
        bucketTitle.setObjectName("SectionTitle")
        bucketHeader.addWidget(bucketTitle)
        bucketHeader.addStretch(1)
        addBucketButton = QPushButton("+ Bucket")
        addBucketButton.setObjectName("Flat")
        addBucketButton.setToolTip("Add a Manual Segregation target (folder on any drive)")
        addBucketButton.clicked.connect(self.addBucket)
        bucketHeader.addWidget(addBucketButton)
        layout.addLayout(bucketHeader)

        self.bucketTree = QTreeWidget()
        self.bucketTree.setHeaderHidden(True)
        self.bucketTree.setRootIsDecorated(False)
        self.bucketTree.setIconSize(QSize(14, 14))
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
        allItem.setIcon(0, self.allIcon)
        allItem.setData(0, ROLE_TYPE, TYPE_ALL)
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
            label = f"{index}. {bucket.name}" if index <= 9 else bucket.name
            item = QTreeWidgetItem([label])
            item.setToolTip(0, f"{bucket.path}\n{'online' if online else 'OFFLINE'}"
                               + (f"\nShortcut: Ctrl+{index}" if index <= 9 else ""))
            item.setIcon(0, self.bucketIcon if online else self.offlineIcon)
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
        online = isOnline(path)
        item.setIcon(0, self.onlineIcon if online else self.offlineIcon)
        item.setToolTip(0, f"{path}\n{'online' if online else 'OFFLINE — drive not connected'}")

    def refreshBadges(self) -> None:
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if item.data(0, ROLE_TYPE) == TYPE_FOLDER:
                self.applyBadge(item, item.data(0, ROLE_PATH))
        for i in range(self.bucketTree.topLevelItemCount()):
            item = self.bucketTree.topLevelItem(i)
            path = item.data(0, ROLE_PATH)
            online = isOnline(path) or isOnline(os.path.dirname(path))
            item.setIcon(0, self.bucketIcon if online else self.offlineIcon)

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
