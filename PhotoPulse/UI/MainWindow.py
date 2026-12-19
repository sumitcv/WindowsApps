"""PhotoPulse main window: toolbar, sidebar, breadcrumb, triage tabs, views, inspector."""
from __future__ import annotations

import os
import threading
import traceback
from collections import defaultdict
from typing import Callable

from PySide6.QtCore import QObject, QRunnable, QSettings, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QCursor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QDialog, QPushButton, QTreeWidget, QTreeWidgetItem, QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox, QProgressBar,
    QSizePolicy, QSlider, QSplitter, QStackedWidget, QTabBar, QToolBar, QToolButton, QVBoxLayout, QWidget,
)

import Actions
import Duplicates
import Scanner
import Thumbnails
from DB import STATUS_DELETE, STATUS_KEEP, STATUS_UNREVIEWED, PhotoDB, ScopeCounts
from UI.GridView import GRID_DEFAULT, GRID_MAX, GRID_MIN, GridView, ThumbBroker
from UI.Inspector import Inspector
from UI.PurgeDialog import PurgeDialog
from UI.ReviewTable import CompactView, DetailsView, FileTableModel, ListModeView
from UI.SidebarTree import SidebarTree
from UI.ViewerDialog import ViewerDialog

TABS = [("all", "All"), (STATUS_UNREVIEWED, "Unreviewed"), (STATUS_KEEP, "Keep"), (STATUS_DELETE, "Delete"),
        ("dupes", "Dupes"), ("starred", "Starred"), ("other", "Other")]
VIEW_MODES = [("details", "Details"), ("list", "List"), ("compact", "Compact"), ("grid", "Grid")]
MEMORY_POLL_MS = 2000
BADGE_POLL_MS = 5000


class TaskSignals(QObject):
    progress = Signal(str, int, int)
    finished = Signal(object)
    failed = Signal(str)


class Task(QRunnable):
    """Background job; fn(progress, cancelEvent) runs on the thread pool."""

    def __init__(self, fn: Callable, cancelEvent: threading.Event):
        super().__init__()
        self.fn = fn
        self.cancelEvent = cancelEvent
        self.signals = TaskSignals()
        self.setAutoDelete(False)

    def run(self) -> None:
        try:
            result = self.fn(lambda text, done=0, total=0: self.signals.progress.emit(text, done, total),
                             self.cancelEvent)
            self.signals.finished.emit(result)
        except Exception:  # noqa: BLE001 - surface any worker failure in the UI
            self.signals.failed.emit(traceback.format_exc())


class BreakdownDialog(QDialog):
    """Per-category and per-extension file counts with exact sizes for the active scope."""

    def __init__(self, scopeLabel: str, breakdown: list[tuple[str, str, int, int]], parent=None):
        super().__init__(parent)
        self.setWindowTitle("File types")
        self.resize(640, 560)
        layout = QVBoxLayout(self)
        totalCount = sum(r[2] for r in breakdown)
        totalBytes = sum(r[3] for r in breakdown)
        headline = QLabel(f"{totalCount:,} files · {Actions.formatBytes(totalBytes)} ({totalBytes:,} B)")
        headline.setObjectName("Headline")
        layout.addWidget(headline)
        scope = QLabel(scopeLabel)
        scope.setObjectName("Muted")
        layout.addWidget(scope)
        tree = QTreeWidget()
        tree.setHeaderLabels(["Type", "Files", "Size", "Size (bytes)"])
        tree.setUniformRowHeights(True)
        tree.setColumnWidth(0, 200)
        tree.setColumnWidth(1, 90)
        tree.setColumnWidth(2, 100)
        byCategory: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
        for kind, ext, count, size in breakdown:
            byCategory[Scanner.categoryFor(kind, ext)].append((ext, count, size))
        for name, count, size in Scanner.summarizeCategories(breakdown):
            parent = QTreeWidgetItem([name, f"{count:,}", Actions.formatBytes(size), f"{size:,}"])
            font = parent.font(0)
            font.setBold(True)
            for col in range(4):
                parent.setFont(col, font)
            for ext, extCount, extSize in byCategory[name]:
                parent.addChild(QTreeWidgetItem([ext.lstrip(".").upper() or "(no extension)", f"{extCount:,}",
                                                 Actions.formatBytes(extSize), f"{extSize:,}"]))
            tree.addTopLevelItem(parent)
        for item in [tree.topLevelItem(i) for i in range(tree.topLevelItemCount())]:
            for child in [item] + [item.child(c) for c in range(item.childCount())]:
                for col in (1, 2, 3):
                    child.setTextAlignment(col, Qt.AlignRight | Qt.AlignVCenter)
        tree.expandAll()
        layout.addWidget(tree, 1)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        layout.addWidget(close, 0, Qt.AlignRight)


class MainWindow(QMainWindow):
    def __init__(self, db: PhotoDB):
        super().__init__()
        self.db = db
        self.dbPath = db.path
        self.settings = QSettings("PhotoPulse", "PhotoPulse")
        self.scopeFolderId: int | None = None
        self.scopeDir: str | None = None
        self.tab = "all"
        self.kindFilter = "media"
        self.sortKey, self.sortDesc = "name", False
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(max(4, os.cpu_count() or 4))
        self.tasks: list[Task] = []
        self.busy = False
        self.viewer: ViewerDialog | None = None
        self.scanningIds: set[int] = set()
        self.scanSeen: dict[int, int] = {}
        self.autoScanPending = False
        self.setWindowTitle("PhotoPulse")
        self.resize(1600, 960)

        budget = int(self.settings.value("pixmapCacheBytes", Thumbnails.PIXMAP_CACHE_DEFAULT))
        self.broker = ThumbBroker(db, budget, self)
        self.model = FileTableModel(db, self)

        self.buildToolbar()
        self.buildCentral()
        self.model.sortRequested.connect(self.onSortRequested)  # after views exist: their headers emit on setup
        self.buildStatusBar()
        self.buildShortcuts()

        self.memoryTimer = QTimer(self)
        self.memoryTimer.timeout.connect(self.checkMemory)
        self.memoryTimer.start(MEMORY_POLL_MS)
        self.badgeTimer = QTimer(self)
        self.badgeTimer.timeout.connect(self.sidebar.refreshBadges)
        self.badgeTimer.start(BADGE_POLL_MS)
        self.searchTimer = QTimer(self)
        self.searchTimer.setSingleShot(True)
        self.searchTimer.setInterval(250)
        self.searchTimer.timeout.connect(self.refreshList)

        videoPaused = str(self.settings.value("videoThumbsPaused", "false")).lower() == "true"
        self.videoThumbsAction.setChecked(videoPaused)
        self.applyVideoThumbsPaused(videoPaused)
        geometry = self.settings.value("geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)
        self.setViewMode(str(self.settings.value("viewMode", "details")))
        self.refreshList()
        QTimer.singleShot(300, self.maybeAutoScan)  # startup scope is "All": indexes every never-scanned folder

    # ================================================================= build
    def buildToolbar(self) -> None:
        bar = QToolBar("Main")
        bar.setMovable(False)
        bar.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.addToolBar(bar)
        self.scanAction = bar.addAction("Scan", lambda: self.startScan(self.foldersInScope()))
        self.scanAction.setToolTip("Scan watched folders in scope for new / changed files (adds deltas)")
        self.autoScanAction = bar.addAction("Auto-scan on select")
        self.autoScanAction.setCheckable(True)
        self.autoScanAction.setChecked(str(self.settings.value("autoScanOnSelect", "true")).lower() == "true")
        self.autoScanAction.setToolTip(
            "When you select a folder that has never been indexed, read its file list and sizes automatically.\n"
            "Metadata only: thumbnails are still made on demand as tiles scroll into view.")
        self.autoScanAction.toggled.connect(self.onAutoScanToggled)
        dupButton = QToolButton()
        dupButton.setText("Duplicates")
        dupButton.setPopupMode(QToolButton.MenuButtonPopup)
        dupMenu = QMenu(dupButton)
        dupMenu.addAction("Find duplicates (size → partial → SHA-256)", self.startDuplicateScan)
        dupMenu.addAction("Queue extras for delete (keep one per group)", self.queueDuplicateExtras)
        dupButton.setMenu(dupMenu)
        dupButton.clicked.connect(self.startDuplicateScan)
        bar.addWidget(dupButton)
        self.reconcileAction = bar.addAction("Reconcile", self.startReconcile)
        self.reconcileAction.setToolTip("Prune vanished files and rebuild counters from the database")
        self.purgeAction = bar.addAction("Purge…", self.openPurge)
        self.purgeAction.setToolTip("Two-step purge of queued files to the Recycle Bin")
        self.cancelAction = bar.addAction("Cancel", self.cancelTasks)
        self.cancelAction.setEnabled(False)
        bar.addSeparator()

        self.viewGroup = QActionGroup(self)
        self.viewGroup.setExclusive(True)
        self.viewActions: dict[str, QAction] = {}
        for key, label in VIEW_MODES:
            action = bar.addAction(label, lambda k=key: self.setViewMode(k))
            action.setCheckable(True)
            self.viewGroup.addAction(action)
            self.viewActions[key] = action
        self.sizeSlider = QSlider(Qt.Horizontal)
        self.sizeSlider.setRange(GRID_MIN, GRID_MAX)
        self.sizeSlider.setValue(int(self.settings.value("gridSize", GRID_DEFAULT)))
        self.sizeSlider.setFixedWidth(140)
        self.sizeSlider.setToolTip("Thumbnail size")
        self.sizeSlider.valueChanged.connect(lambda v: self.grid.setTileSize(v))
        bar.addWidget(self.sizeSlider)
        self.videoThumbsAction = bar.addAction("Pause Video Thumbs", self.toggleVideoThumbs)
        self.videoThumbsAction.setCheckable(True)
        self.videoThumbsAction.setToolTip("Stop / resume extracting video poster frames (photos are unaffected)")
        bar.addSeparator()

        self.kindCombo = QComboBox()
        self.kindCombo.addItem("Photos + Videos", "media")
        self.kindCombo.addItem("Photos", "photo")
        self.kindCombo.addItem("Videos", "video")
        self.kindCombo.currentIndexChanged.connect(self.onKindChanged)
        bar.addWidget(self.kindCombo)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        bar.addWidget(spacer)
        self.searchEdit = QLineEdit()
        self.searchEdit.setPlaceholderText("Filter by name…  (Ctrl+F)")
        self.searchEdit.setClearButtonEnabled(True)
        self.searchEdit.setFixedWidth(260)
        self.searchEdit.textChanged.connect(lambda _t: self.searchTimer.start())
        bar.addWidget(self.searchEdit)

    def buildCentral(self) -> None:
        self.sidebar = SidebarTree(self.db)
        self.sidebar.scopeSelected.connect(self.onScopeSelected)
        self.sidebar.foldersChanged.connect(self.onFoldersChanged)
        self.sidebar.rescanRequested.connect(
            lambda fid: self.startScan(self.db.watchedFolders() if fid is None else
                                       [f for f in self.db.watchedFolders() if f.id == fid]))

        center = QWidget()
        center.setObjectName("Central")
        centerLayout = QVBoxLayout(center)
        centerLayout.setContentsMargins(0, 0, 0, 0)
        centerLayout.setSpacing(0)
        crumbRow = QHBoxLayout()
        crumbRow.setContentsMargins(10, 6, 10, 0)
        self.crumbBox = QHBoxLayout()
        self.crumbBox.setSpacing(0)
        crumbRow.addLayout(self.crumbBox)
        crumbRow.addStretch(1)
        self.scopeCountsLabel = QLabel("")
        self.scopeCountsLabel.setObjectName("Metric")
        self.scopeCountsLabel.setTextInteractionFlags(Qt.TextSelectableByMouse)
        crumbRow.addWidget(self.scopeCountsLabel)
        centerLayout.addLayout(crumbRow)

        breakdownRow = QHBoxLayout()
        breakdownRow.setContentsMargins(14, 0, 10, 0)
        self.breakdownLabel = QLabel("")
        self.breakdownLabel.setObjectName("Muted")
        self.breakdownLabel.setTextFormat(Qt.RichText)
        breakdownRow.addWidget(self.breakdownLabel, 1)
        breakdownButton = QToolButton()
        breakdownButton.setObjectName("Crumb")
        breakdownButton.setText("File types ▸")
        breakdownButton.setToolTip("Every file type in this folder with counts and exact sizes")
        breakdownButton.clicked.connect(self.showBreakdown)
        breakdownRow.addWidget(breakdownButton)
        centerLayout.addLayout(breakdownRow)

        tabRow = QHBoxLayout()
        tabRow.setContentsMargins(6, 2, 10, 0)
        self.tabBar = QTabBar()
        self.tabBar.setDrawBase(False)
        self.tabBar.setExpanding(False)
        for _, label in TABS:
            self.tabBar.addTab(label)
        self.tabBar.currentChanged.connect(self.onTabChanged)
        tabRow.addWidget(self.tabBar)
        tabRow.addStretch(1)
        self.otherHint = QLabel("Non-media files: Open in Explorer (E) or Move (M). Never triaged or purged.")
        self.otherHint.setObjectName("Muted")
        self.otherHint.setVisible(False)
        tabRow.addWidget(self.otherHint)
        centerLayout.addLayout(tabRow)

        self.stack = QStackedWidget()
        self.details = DetailsView(self.model)
        self.listView = ListModeView(self.model)
        self.compact = CompactView(self.model)
        self.grid = GridView(self.model, self.broker)
        self.grid.setTileSize(self.sizeSlider.value())
        self.selection = self.details.selectionModel()
        self.views = {"details": self.details, "list": self.listView, "compact": self.compact, "grid": self.grid}
        for key, view in self.views.items():
            if view is not self.details:
                view.setSelectionModel(self.selection)
            view.doubleClicked.connect(lambda _i: self.runAction("open"))
            view.setContextMenuPolicy(Qt.CustomContextMenu)
            view.customContextMenuRequested.connect(self.showViewMenu)
            self.stack.addWidget(view)
        self.selection.selectionChanged.connect(lambda *_: self.updateInspector())
        self.selection.currentChanged.connect(lambda *_: self.updateInspector())
        self.selection.currentChanged.connect(lambda *_: self.syncViewer())
        centerLayout.addWidget(self.stack, 1)

        self.inspector = Inspector(self.broker)
        self.inspector.actionRequested.connect(self.runAction)

        splitter = QSplitter(Qt.Horizontal)
        splitter.addWidget(self.sidebar)
        splitter.addWidget(center)
        splitter.addWidget(self.inspector)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)
        splitter.setSizes([280, 1000, 340])
        splitter.setChildrenCollapsible(False)
        self.splitter = splitter
        state = self.settings.value("splitter")
        if state is not None:
            splitter.restoreState(state)
        self.setCentralWidget(splitter)
        self.rebuildBreadcrumb()

    def buildStatusBar(self) -> None:
        status = self.statusBar()
        self.messageLabel = QLabel("Ready")
        status.addWidget(self.messageLabel, 1)
        self.progress = QProgressBar()
        self.progress.setFixedWidth(220)
        self.progress.setVisible(False)
        status.addPermanentWidget(self.progress)
        self.memoryLabel = QLabel("")
        status.addPermanentWidget(self.memoryLabel)

    def buildShortcuts(self) -> None:
        bindings = {"K": "keep", "X": "delete", "Delete": "delete", "S": "star", "M": "move", "U": "reset",
                    "E": "explorer", "Return": "open"}
        for key, action in bindings.items():
            QShortcut(QKeySequence(key), self, activated=lambda a=action: self.runAction(a))
        for index in range(1, 10):
            QShortcut(QKeySequence(f"Ctrl+{index}"), self, activated=lambda i=index: self.moveToBucketIndex(i - 1))
        QShortcut(QKeySequence("Ctrl+F"), self, activated=lambda: (self.searchEdit.setFocus(), self.searchEdit.selectAll()))
        QShortcut(QKeySequence("F5"), self, activated=self.refreshList)
        QShortcut(QKeySequence("Ctrl+A"), self, activated=lambda: self.currentView().selectAll())

    # ================================================================ scope
    def onScopeSelected(self, folderId, path) -> None:
        self.scopeFolderId = folderId
        self.scopeDir = path
        self.rebuildBreadcrumb()
        self.refreshList()
        self.maybeAutoScan()

    def autoScanEnabled(self) -> bool:
        return self.autoScanAction.isChecked()

    def onAutoScanToggled(self, enabled: bool) -> None:
        self.settings.setValue("autoScanOnSelect", enabled)
        self.refreshCounts()
        if enabled:
            self.maybeAutoScan()

    def scopeScanStatus(self, indexedFiles: int) -> Scanner.ScopeScanStatus:
        folders = self.db.watchedFolders()
        inScope = folders if self.scopeFolderId is None else [f for f in folders if f.id == self.scopeFolderId]
        seen = sum(self.scanSeen.get(f.id, 0) for f in inScope)
        return Scanner.scopeScanStatus(folders, self.scopeFolderId, self.scanningIds, indexedFiles, seen)

    def maybeAutoScan(self) -> None:
        """Index (metadata only) the never-scanned, online folders of the active scope, if the setting is on."""
        if not self.autoScanEnabled():
            return
        status = self.scopeScanStatus(0)
        if not status.pending:
            return
        if self.busy:
            self.autoScanPending = True  # picked up as soon as the running task finishes
            self.refreshCounts()
            return
        self.startScan(status.pending)

    def onFoldersChanged(self) -> None:
        folders = self.db.watchedFolders()
        if self.scopeFolderId is not None and all(f.id != self.scopeFolderId for f in folders):
            self.scopeFolderId, self.scopeDir = None, None
        self.rebuildBreadcrumb()
        self.refreshList()
        if not self.autoScanEnabled():
            return  # manual mode: the header says "Not scanned yet" until Scan is pressed
        pending = [f for f in folders if f.lastScanAt is None or f.id == self.scopeFolderId]
        if pending:
            if self.busy:
                self.autoScanPending = True
            else:
                self.startScan(pending)

    def foldersInScope(self):
        folders = self.db.watchedFolders()
        if self.scopeFolderId is None:
            return folders
        return [f for f in folders if f.id == self.scopeFolderId]

    def scopeLabel(self) -> str:
        if self.scopeFolderId is None:
            return "All watched folders"
        return self.scopeDir or ""

    def rebuildBreadcrumb(self) -> None:
        while self.crumbBox.count():
            item = self.crumbBox.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        crumbs: list[tuple[str, int | None, str | None]] = [("All folders", None, None)]
        folder = self.db.watchedFolder(self.scopeFolderId) if self.scopeFolderId is not None else None
        if folder is not None:
            crumbs.append((folder.displayName, folder.id, folder.path))
            if self.scopeDir:
                rel = os.path.relpath(self.scopeDir, folder.path)
                if rel not in (".", "") and not rel.startswith(".."):
                    accumulated = folder.path
                    for part in rel.split(os.sep):
                        accumulated = os.path.join(accumulated, part)
                        crumbs.append((part, folder.id, accumulated))
        for index, (label, folderId, path) in enumerate(crumbs):
            if index:
                sep = QLabel("›")
                sep.setObjectName("Muted")
                self.crumbBox.addWidget(sep)
            button = QToolButton()
            button.setObjectName("Crumb")
            button.setText(label)
            button.setToolTip(path or "All watched folders")
            button.clicked.connect(lambda _=False, f=folderId, p=path: self.sidebar.selectScope(f, p))
            self.crumbBox.addWidget(button)

    # ================================================================= list
    def onTabChanged(self, index: int) -> None:
        self.tab = TABS[index][0]
        self.kindCombo.setEnabled(self.tab != "other")
        self.otherHint.setVisible(self.tab == "other")
        self.refreshList()

    def onKindChanged(self, _index: int) -> None:
        self.kindFilter = self.kindCombo.currentData()
        self.refreshList()

    def onSortRequested(self, key: str, descending: bool) -> None:
        self.sortKey, self.sortDesc = key, descending
        self.refreshList()

    def refreshList(self) -> None:
        currentId = self.currentFileId()
        ids = self.db.queryFileIds(self.scopeFolderId, self.scopeDir, self.tab, self.kindFilter,
                                   self.searchEdit.text().strip(), self.sortKey, self.sortDesc)
        self.model.setIds(ids)
        if ids:
            row = self.model.rowForId(currentId) if currentId is not None else None
            self.setCurrentRow(row if row is not None else 0)
        self.updateInspector()
        self.refreshCounts()
        self.syncViewer()

    def refreshCounts(self) -> None:
        counts: ScopeCounts = self.db.scopeCounts(self.scopeFolderId, self.scopeDir)
        fmt = Actions.formatBytes
        status = self.scopeScanStatus(counts.totalCount)
        self.tabBar.setTabText(3, f"Delete ({counts.queuedDelete:,})")
        self.purgeAction.setEnabled(counts.queuedDelete > 0 and not self.busy)
        self.purgeAction.setText(f"Purge {counts.queuedDelete:,}…" if counts.queuedDelete else "Purge…")
        if not status.hasCounts:
            self.showUnscannedHeader(status)
            return
        self.scopeCountsLabel.setText(
            f"Media {counts.mediaCount:,} · {fmt(counts.mediaBytes)}    "
            f"Other {counts.otherCount:,} · {fmt(counts.otherBytes)}    "
            f"Total {counts.totalCount:,} · {fmt(counts.totalBytes)}")
        self.scopeCountsLabel.setToolTip(
            f"Media bytes: {counts.mediaBytes:,}\nOther bytes: {counts.otherBytes:,}\n"
            f"Total bytes: {counts.totalBytes:,}\nQueued delete bytes: {counts.queuedDeleteBytes:,}")
        self.breakdown = self.db.extensionBreakdown(self.scopeFolderId, self.scopeDir)
        parts = [f"<b style='color:#ffffff'>Files {sum(r[2] for r in self.breakdown):,}</b>"]
        parts += [f"{name} <b style='color:#d7dce4'>{count:,}</b>"
                  for name, count, _ in Scanner.summarizeCategories(self.breakdown)]
        if status.label:  # "All folders" with some folders still unindexed: counts are real but incomplete
            parts.append(f"<b style='color:#f2c94c'>{status.label}</b>")
        self.breakdownLabel.setText("&nbsp;&nbsp;·&nbsp;&nbsp;".join(parts))
        self.tabBar.setTabText(6, f"Other ({counts.otherCount:,})")
        if not self.busy:
            self.messageLabel.setText(f"{self.model.rowCount():,} items in view · queued for delete "
                                      f"{counts.queuedDelete:,} ({fmt(counts.queuedDeleteBytes)})")

    def showUnscannedHeader(self, status: Scanner.ScopeScanStatus) -> None:
        """Header / status bar for a scope that has not been indexed yet: never show a misleading "Files 0"."""
        if status.state == Scanner.SCAN_STATE_SCANNING:
            hint = "file list and sizes only; thumbnails load on demand"
        elif status.state == Scanner.SCAN_STATE_OFFLINE:
            hint = "connect the drive, then press Scan"
        elif self.autoScanEnabled() and status.pending and (self.busy or self.autoScanPending):
            hint = "will start when the current task finishes"
        else:
            hint = "press Scan, or turn on Auto-scan on select"
        self.scopeCountsLabel.setText("Media —    Other —    Total —")
        self.scopeCountsLabel.setToolTip(status.label)
        self.breakdownLabel.setText(f"<b style='color:#f2c94c'>{status.label}</b>&nbsp;&nbsp;·&nbsp;&nbsp;{hint}")
        self.tabBar.setTabText(6, "Other (—)")
        if not self.busy:
            self.messageLabel.setText(f"{status.label} · {hint}")

    def showBreakdown(self) -> None:
        BreakdownDialog(self.scopeLabel(), self.db.extensionBreakdown(self.scopeFolderId, self.scopeDir), self).exec()

    def setViewMode(self, mode: str) -> None:
        if mode not in self.views:
            mode = "details"
        self.viewActions[mode].setChecked(True)
        self.stack.setCurrentWidget(self.views[mode])
        self.sizeSlider.setEnabled(mode == "grid")
        index = self.selection.currentIndex()
        if index.isValid():
            self.views[mode].scrollTo(index)
        self.views[mode].setFocus()

    def currentView(self):
        return self.stack.currentWidget()

    def currentFileId(self) -> int | None:
        index = self.selection.currentIndex()
        return self.model.fileId(index.row()) if index.isValid() else None

    def selectedIds(self) -> list[int]:
        rows = sorted({i.row() for i in self.selection.selectedIndexes()})
        if not rows:
            index = self.selection.currentIndex()
            rows = [index.row()] if index.isValid() else []
        return [fid for fid in (self.model.fileId(r) for r in rows) if fid is not None]

    def setCurrentRow(self, row: int) -> None:
        row = max(0, min(row, self.model.rowCount() - 1))
        index = self.model.index(row, 0)
        self.selection.setCurrentIndex(index, self.selection.SelectionFlag.ClearAndSelect
                                       | self.selection.SelectionFlag.Rows)
        self.currentView().scrollTo(index)

    def toggleVideoThumbs(self) -> None:
        paused = self.videoThumbsAction.isChecked()
        self.applyVideoThumbsPaused(paused)
        self.settings.setValue("videoThumbsPaused", paused)

    def applyVideoThumbsPaused(self, paused: bool) -> None:
        self.broker.setVideoPaused(paused)
        self.videoThumbsAction.setText("Resume Video Thumbs" if paused else "Pause Video Thumbs")
        if hasattr(self, "memoryLabel"):
            self.checkMemory()

    def updateInspector(self) -> None:
        fileId = self.currentFileId()
        self.broker.pin(fileId)
        row = self.db.getRow(fileId) if fileId is not None else None
        self.inspector.showRow(row, len(self.selectedIds()))

    # ============================================================== actions
    def runAction(self, action: str, advance: bool | None = None) -> None:
        ids = self.selectedIds()
        if not ids:
            return
        if action in ("keep", "delete", "reset"):
            status = {"keep": STATUS_KEEP, "delete": STATUS_DELETE, "reset": STATUS_UNREVIEWED}[action]
            Actions.setStatus(self.db, ids, status)
            self.afterTriage(ids, advance=len(ids) == 1 if advance is None else advance)
        elif action == "star":
            Actions.toggleStar(self.db, ids)
            self.afterTriage(ids, advance=False)
        elif action == "move":
            self.showMoveMenu(ids)
        elif action == "explorer":
            row = self.db.getRow(ids[0])
            if row:
                Actions.openInExplorer(row.path)
        elif action == "open":
            row = self.db.getRow(ids[0])
            if row is not None and row.isMedia:
                self.openViewer()
            elif row is not None and os.path.exists(row.path):
                Actions.openWithDefaultApp(row.path)
        elif action == "external":
            row = self.db.getRow(ids[0])
            if row is not None and os.path.exists(row.path):
                Actions.openWithDefaultApp(row.path)

    # ================================================================ viewer
    def openViewer(self) -> None:
        if self.viewer is None:
            self.viewer = ViewerDialog(self.broker, self)
            self.viewer.stepRequested.connect(self.stepViewer)
            self.viewer.actionRequested.connect(self.runViewerAction)
        self.viewer.show()
        self.viewer.raise_()
        self.viewer.activateWindow()
        self.syncViewer(force=True)

    def viewerOpen(self) -> bool:
        return self.viewer is not None and self.viewer.isVisible()

    def syncViewer(self, force: bool = False) -> None:
        """Mirror the main window's current file (and its neighbours for prefetch) into the viewer."""
        if not (force or self.viewerOpen()):
            return
        fileId = self.currentFileId()
        row = self.db.getRow(fileId) if fileId is not None else None
        if row is None:
            self.viewer.showRow(None, 0, self.model.rowCount())
            return
        position = self.model.rowForId(fileId)
        prevId, nextId = self.model.neighborIds(fileId)
        neighbors = self.db.getRows([i for i in (prevId, nextId) if i is not None])
        self.viewer.showRow(row, position + 1, self.model.rowCount(), neighbors.get(prevId), neighbors.get(nextId))

    def stepViewer(self, delta: int) -> None:
        index = self.selection.currentIndex()
        target = self.model.stepFrom(self.currentFileId(), delta, index.row() if index.isValid() else 0)
        if target is not None:
            self.setCurrentRow(self.model.rowForId(target))

    def runViewerAction(self, action: str) -> None:
        """Triage from the viewer always targets the single file on screen, never a stale multi-selection."""
        index = self.selection.currentIndex()
        if not index.isValid():
            return
        self.setCurrentRow(index.row())
        if action in ("keep", "delete", "reset"):
            self.runAction(action, advance=self.viewer.autoAdvance.isChecked())
        else:
            self.runAction(action)
        self.syncViewer()

    def afterTriage(self, ids: list[int], advance: bool) -> None:
        """Repaint changed rows; rows that left the current tab (e.g. X in All) disappear immediately."""
        rows = self.db.getRows(ids)
        gone = [i for i in ids if i in rows and not PhotoDB.tabMatches(rows[i], self.tab, self.kindFilter)]
        index = self.selection.currentIndex()
        goneRows = [r for r in (self.model.rowForId(i) for i in gone) if r is not None]
        position = min(goneRows) if goneRows else (index.row() if index.isValid() else 0)
        if gone:
            self.model.removeIds(gone)
        goneSet = set(gone)
        self.model.refreshIds([i for i in ids if i not in goneSet])
        if self.model.rowCount():
            if gone:
                self.setCurrentRow(min(position, self.model.rowCount() - 1))  # next item slides into place
            elif advance and position + 1 < self.model.rowCount():
                self.setCurrentRow(position + 1)
        self.updateInspector()
        self.refreshCounts()
        self.syncViewer()

    def showMoveMenu(self, ids: list[int]) -> None:
        menu = QMenu(self)
        for index, bucket in enumerate(self.db.buckets(), start=1):
            label = f"{bucket.name}   ({bucket.path})" + (f"   Ctrl+{index}" if index <= 9 else "")
            menu.addAction(label, lambda p=bucket.path: self.startMove(ids, p))
        if menu.actions():
            menu.addSeparator()
        menu.addAction("Choose folder…", lambda: self.chooseMoveTarget(ids))
        menu.exec(QCursor.pos())

    def chooseMoveTarget(self, ids: list[int]) -> None:
        path = QFileDialog.getExistingDirectory(self, f"Move {len(ids)} file(s) to")
        if path:
            self.startMove(ids, path)

    def moveToBucketIndex(self, index: int) -> None:
        buckets = self.db.buckets()
        ids = self.selectedIds()
        if ids and 0 <= index < len(buckets):
            self.startMove(ids, buckets[index].path)

    def showViewMenu(self, pos) -> None:
        ids = self.selectedIds()
        if not ids:
            return
        menu = QMenu(self)
        row = self.db.getRow(ids[0])
        media = row is not None and row.isMedia
        for label, action, needsMedia in (("Keep\tK", "keep", True), ("Queue delete\tX", "delete", True),
                                          ("Star\tS", "star", True), ("Reset\tU", "reset", True),
                                          (None, None, False), ("Move…\tM", "move", False),
                                          ("Show in Explorer\tE", "explorer", False),
                                          ("Open in viewer\tEnter", "open", False),
                                          ("Open in external app", "external", False)):
            if label is None:
                menu.addSeparator()
                continue
            act = menu.addAction(label, lambda a=action: self.runAction(a))
            act.setEnabled(media or not needsMedia)
        menu.exec(self.currentView().viewport().mapToGlobal(pos))

    def queueDuplicateExtras(self) -> None:
        ids = self.db.queryFileIds(self.scopeFolderId, self.scopeDir, "dupes", "media")
        groups: dict[int, list] = defaultdict(list)
        for row in self.db.getRows(ids).values():
            groups[row.dupGroup].append(row)
        extras = Duplicates.pickExtras(groups)
        if not extras:
            QMessageBox.information(self, "Duplicates", "No duplicate groups in scope. Run Find duplicates first.")
            return
        answer = QMessageBox.question(
            self, "Queue duplicate extras",
            f"Queue {len(extras):,} extra copies for delete across {len(groups):,} groups?\n"
            "One copy per group is kept (starred → marked Keep → oldest). Nothing is deleted until you Purge.")
        if answer == QMessageBox.Yes:
            Actions.setStatus(self.db, extras, STATUS_DELETE)
            self.refreshList()

    # ======================================================= background jobs
    def startTask(self, label: str, fn: Callable, onDone: Callable[[object], None]) -> None:
        if self.busy:
            QMessageBox.information(self, "Busy", "Another operation is running. Cancel it or wait.")
            return
        self.busy = True
        cancelEvent = threading.Event()
        task = Task(fn, cancelEvent)
        self.tasks.append(task)
        self.cancelAction.setEnabled(True)
        for action in (self.scanAction, self.reconcileAction, self.purgeAction):
            action.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self.messageLabel.setText(label)

        def finish() -> None:
            self.busy = False
            self.tasks.remove(task)
            self.scanningIds = set()
            if self.autoScanPending:
                self.autoScanPending = False
                QTimer.singleShot(0, self.maybeAutoScan)
            self.cancelAction.setEnabled(False)
            self.scanAction.setEnabled(True)
            self.reconcileAction.setEnabled(True)
            self.progress.setVisible(False)

        def onFinished(result) -> None:
            finish()
            onDone(result)

        def onFailed(text: str) -> None:
            finish()
            self.refreshList()
            QMessageBox.critical(self, "Operation failed", text[-2000:])

        task.signals.progress.connect(self.onTaskProgress)
        task.signals.finished.connect(onFinished)
        task.signals.failed.connect(onFailed)
        self.pool.start(task)

    def onTaskProgress(self, text: str, done: int, total: int) -> None:
        self.messageLabel.setText(text)
        if self.scanningIds and (self.scopeFolderId is None or self.scopeFolderId in self.scanningIds):
            self.refreshCounts()  # live "Scanning — N files found so far" in the header
        if total > 0:
            self.progress.setRange(0, total)
            self.progress.setValue(done)
        else:
            self.progress.setRange(0, 0)

    def cancelTasks(self) -> None:
        for task in self.tasks:
            task.cancelEvent.set()
        self.messageLabel.setText("Cancelling…")

    def startScan(self, folders) -> None:
        folders = list(folders)
        if not folders:
            return
        if self.busy:
            QMessageBox.information(self, "Busy", "Another operation is running. Cancel it or wait.")
            return
        dbPath = self.dbPath
        seen = self.scanSeen
        seen.clear()
        self.scanningIds = {f.id for f in folders}

        def job(progress, cancelEvent):
            lock = threading.Lock()

            def onProgress(folderId: int, count: int, current: str) -> None:
                with lock:
                    seen[folderId] = count
                    total = sum(seen.values())
                progress(f"Scanning… {total:,} files · {current}")

            return Scanner.scanFolders(dbPath, folders, cancelEvent, onProgress)

        def done(results) -> None:
            self.scanningIds = set()
            self.scanSeen.clear()
            inserted = sum(r.inserted for r in results)
            changed = sum(r.changed for r in results)
            offline = [r.folderId for r in results if r.offline]
            errors = sum(len(r.errors) for r in results)
            self.sidebar.refreshBadges()
            self.refreshList()
            text = f"Scan done: {inserted:,} new, {changed:,} changed"
            if offline:
                text += f" · {len(offline)} folder(s) offline"
            if errors:
                text += f" · {errors:,} unreadable entries"
            if any(r.cancelled for r in results):
                text += " · cancelled"
            self.messageLabel.setText(text)

        self.startTask(f"Scanning {len(folders)} folder(s)…", job, done)
        self.refreshCounts()

    def startDuplicateScan(self) -> None:
        dbPath = self.dbPath
        folderIds = [f.id for f in self.foldersInScope()]

        def job(progress, cancelEvent):
            db = PhotoDB(dbPath)
            try:
                return Duplicates.runDuplicateScan(
                    db, folderIds, cancelEvent,
                    lambda stage, done, total: progress(f"Duplicates: {stage} {done:,}/{total:,}", done, total))
            finally:
                db.close()

        def done(report) -> None:
            self.tabBar.setCurrentIndex(4)
            self.refreshList()
            self.messageLabel.setText(
                f"Duplicates: {len(report.groups):,} groups · reclaimable {Actions.formatBytes(report.reclaimableBytes)}"
                f" · {len(report.hardlinkGroups):,} hard-link sets ignored" + (" · cancelled" if report.cancelled else ""))

        self.startTask("Finding duplicates…", job, done)

    def startReconcile(self) -> None:
        dbPath = self.dbPath
        folders = [f for f in self.foldersInScope() if Scanner.isOnline(f.path)]
        skipped = len(self.foldersInScope()) - len(folders)

        def job(progress, cancelEvent):
            db = PhotoDB(dbPath)
            pruned = 0
            try:
                for index, folder in enumerate(folders, start=1):
                    if cancelEvent.is_set():
                        break
                    progress(f"Reconciling {folder.path}", index, len(folders))
                    pruned += db.reconcileFolder(folder.id)[1]
            finally:
                db.close()
            return pruned

        def done(pruned) -> None:
            self.refreshList()
            text = f"Reconciled {len(folders)} folder(s), pruned {pruned:,} missing entries"
            if skipped:
                text += f" · {skipped} offline folder(s) skipped"
            self.messageLabel.setText(text)

        self.startTask("Reconciling counters…", job, done)

    def startMove(self, ids: list[int], target: str) -> None:
        dbPath = self.dbPath

        def job(progress, cancelEvent):
            db = PhotoDB(dbPath)
            try:
                return Actions.moveFiles(db, ids, target,
                                         progress=lambda d, t: progress(f"Moving {d:,}/{t:,}", d, t))
            finally:
                db.close()

        def done(result) -> None:
            self.broker.forget(ids)
            self.refreshList()
            self.reportResult(result, f"Moved to {target}")

        self.startTask(f"Moving {len(ids):,} file(s)…", job, done)

    def openPurge(self) -> None:
        ids = self.db.queryFileIds(self.scopeFolderId, self.scopeDir, STATUS_DELETE, "media")
        if not ids:
            QMessageBox.information(self, "Purge", "Nothing is queued for delete in this scope.")
            return
        rowsById = self.db.getRows(ids)
        rows = [rowsById[i] for i in ids if i in rowsById]
        dialog = PurgeDialog(rows, self.scopeLabel(), self)
        if dialog.exec() != PurgeDialog.Accepted:
            return
        dbPath = self.dbPath

        def job(progress, cancelEvent):
            db = PhotoDB(dbPath)
            try:
                return Actions.purgeFiles(db, ids, progress=lambda d, t: progress(f"Purging {d:,}/{t:,}", d, t))
            finally:
                db.close()

        def done(result) -> None:
            self.broker.forget(ids)
            self.refreshList()
            self.reportResult(result, "Purged to Recycle Bin")

        self.startTask(f"Purging {len(ids):,} file(s)…", job, done)

    def reportResult(self, result: Actions.ActionResult, verb: str) -> None:
        text = f"{verb}: {result.okCount:,} files ({Actions.formatBytes(result.okBytes)})"
        if result.failed:
            text += f", {len(result.failed):,} failed"
            details = "\n".join(f"{p}: {e}" for p, e in result.failed[:20])
            QMessageBox.warning(self, "Some files failed", f"{text}\n\n{details}\n\nAudit log: {result.csvPath}")
        self.messageLabel.setText(text + (f" · audit {result.csvPath}" if result.csvPath else ""))

    # =============================================================== memory
    def checkMemory(self) -> None:
        rss = Thumbnails.getRssBytes()
        paused = rss > Thumbnails.PREFETCH_PAUSE_RSS
        if paused != self.broker.prefetchPaused:
            self.broker.setPrefetchPaused(paused)
        running, queued = self.broker.videoStats()
        if self.broker.videoPaused:
            videoText = " · video thumbs paused"
        elif running or queued:
            videoText = f" · video thumbs {running} running, {queued} queued"
        else:
            videoText = ""
        self.memoryLabel.setText(
            f"RAM {Actions.formatBytes(rss)} · thumbs {Actions.formatBytes(self.broker.cache.used)}" + videoText
            + ("  · RAM high: prefetch paused, video throttled" if paused else ""))

    def closeEvent(self, event) -> None:
        self.cancelTasks()
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("splitter", self.splitter.saveState())
        self.settings.setValue("viewMode", next(k for k, v in self.views.items() if v is self.currentView()))
        self.settings.setValue("gridSize", self.sizeSlider.value())
        self.broker.shutdown()
        self.pool.waitForDone(3000)
        super().closeEvent(event)
