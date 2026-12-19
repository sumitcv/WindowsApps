"""Thumbnail grid view and the shared ThumbBroker.

ThumbBroker decodes thumbnails on a process pool (one worker per spare
core), keeps decoded pixmaps in a 512-1024 MB byte-budget LRU, serves the
most recently requested tiles first (LIFO, so fast scrolling never waits on
stale tiles) and suspends speculative prefetch when RSS exceeds 1.5 GB.
"""
from __future__ import annotations

import os
from collections import OrderedDict
from pathlib import Path
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor

from PySide6.QtCore import QObject, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen, QPixmap, QPolygon
from PySide6.QtWidgets import QAbstractItemView, QListView, QStyle, QStyledItemDelegate

import Thumbnails
from Actions import formatExactBytes
from DB import KIND_PHOTO, KIND_VIDEO, FileRow, PhotoDB
from UI.ReviewTable import ROLE_ROW, STATUS_COLORS, FileTableModel, enableDragOut

GRID_MIN, GRID_MAX, GRID_DEFAULT = 96, 320, 180
WANTED_LIMIT = 4000
PREFETCH_SCREENS = 2
TEXT_BAND = 52  # name + exact size lines under each tile


class ThumbBroker(QObject):
    thumbReady = Signal(int)
    resultArrived = Signal(int, object)

    def __init__(self, db: PhotoDB, cacheBudget: int = Thumbnails.PIXMAP_CACHE_DEFAULT, parent=None):
        super().__init__(parent)
        self.db = db
        self.cache = Thumbnails.ByteLRU(Thumbnails.clampCacheBudget(cacheBudget),
                                        costFn=lambda pix: max(1, pix.width() * pix.height() * 4))
        self.thumbRoot = str(Thumbnails.thumbsDir())
        self.workers = max(1, (os.cpu_count() or 4) - 1)
        self.executor: Executor = self.makeExecutor()
        self.maxInflight = self.workers * 2
        self.inflight: set[int] = set()
        self.wanted: OrderedDict[int, tuple] = OrderedDict()
        self.failed: set[int] = set()
        self.prefetchPaused = False
        self.pendingDims: list[tuple[int, int, int]] = []
        self.resultArrived.connect(self.onResult, Qt.QueuedConnection)
        self.dimsTimer = QTimer(self)
        self.dimsTimer.setInterval(1500)
        self.dimsTimer.timeout.connect(self.flushDimensions)
        self.dimsTimer.start()

    def makeExecutor(self) -> Executor:
        try:
            return ProcessPoolExecutor(max_workers=self.workers)
        except (OSError, NotImplementedError, ValueError):
            return ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="thumb")

    def shutdown(self) -> None:
        self.dimsTimer.stop()
        self.flushDimensions()
        self.wanted.clear()
        self.executor.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------- requests
    def pixmapFor(self, row: FileRow, request: bool = True) -> QPixmap | None:
        pix = self.cache.get(row.id)
        if pix is not None or not request:
            return pix
        if row.kind not in (KIND_PHOTO, KIND_VIDEO) or row.id in self.failed:
            return None
        diskPath = Thumbnails.thumbPathFor(row.path, row.size, row.mtime, Path(self.thumbRoot))
        if diskPath.exists() and (row.width or row.kind == KIND_VIDEO):
            image = QImage(str(diskPath))
            if not image.isNull():
                pix = QPixmap.fromImage(image)
                self.cache.put(row.id, pix)
                return pix
        self.enqueue(row, front=False)
        return None

    def prefetch(self, rows: list[FileRow]) -> None:
        if self.prefetchPaused:
            return
        for row in rows:
            if row.id not in self.cache and row.kind in (KIND_PHOTO, KIND_VIDEO) and row.id not in self.failed:
                self.enqueue(row, front=True)

    def enqueue(self, row: FileRow, front: bool) -> None:
        if row.id in self.inflight:
            return
        args = (row.path, row.kind, row.size, row.mtime, self.thumbRoot)
        if row.id in self.wanted:
            if not front:
                self.wanted.move_to_end(row.id)
        else:
            self.wanted[row.id] = args
            if front:
                self.wanted.move_to_end(row.id, last=False)
        while len(self.wanted) > WANTED_LIMIT:
            self.wanted.popitem(last=False)
        self.pump()

    def pump(self) -> None:
        while self.wanted and len(self.inflight) < self.maxInflight:
            fileId, args = self.wanted.popitem(last=True)
            self.inflight.add(fileId)
            try:
                future = self.executor.submit(Thumbnails.generateThumb, *args)
            except RuntimeError:
                self.inflight.discard(fileId)
                return
            future.add_done_callback(lambda f, fid=fileId: self.resultArrived.emit(fid, f))

    def onResult(self, fileId: int, future) -> None:
        self.inflight.discard(fileId)
        try:
            thumbPath, width, height = future.result()
        except Exception:  # noqa: BLE001 - a crashed decode just shows a placeholder
            thumbPath, width, height = None, 0, 0
        if thumbPath:
            image = QImage(thumbPath)
            if not image.isNull():
                self.cache.put(fileId, QPixmap.fromImage(image))
            if width and height:
                self.pendingDims.append((fileId, width, height))
        else:
            self.failed.add(fileId)
        self.thumbReady.emit(fileId)
        self.pump()

    def flushDimensions(self) -> None:
        if not self.pendingDims:
            return
        items, self.pendingDims = self.pendingDims, []
        with self.db.transaction() as cur:
            cur.executemany("UPDATE files SET width=?, height=? WHERE id=?", [(w, h, i) for i, w, h in items])

    def setPrefetchPaused(self, paused: bool) -> None:
        self.prefetchPaused = paused
        if paused:
            self.wanted.clear()

    def forget(self, ids) -> None:
        for fileId in ids:
            self.cache.discard(fileId)
            self.wanted.pop(fileId, None)


def drawPlaceholder(painter: QPainter, rect: QRect, row: FileRow) -> None:
    painter.fillRect(rect, QColor("#171c24"))
    painter.setPen(QPen(QColor("#56627a")))
    if row.kind == KIND_VIDEO:
        cx, cy, r = rect.center().x(), rect.center().y(), max(10, rect.width() // 8)
        painter.setBrush(QColor("#56627a"))
        painter.drawPolygon(QPolygon([QPoint(cx - r // 2, cy - r), QPoint(cx - r // 2, cy + r), QPoint(cx + r, cy)]))
        painter.setBrush(Qt.NoBrush)
    else:
        font = QFont(painter.font())
        font.setBold(True)
        font.setPointSize(max(9, rect.width() // 10))
        painter.setFont(font)
        painter.drawText(rect, Qt.AlignCenter, row.ext.lstrip(".").upper() or "FILE")


class GridDelegate(QStyledItemDelegate):
    def __init__(self, broker: ThumbBroker, parent=None):
        super().__init__(parent)
        self.broker = broker
        self.tile = GRID_DEFAULT

    def sizeHint(self, option, index) -> QSize:
        return QSize(self.tile + 12, self.tile + TEXT_BAND)

    def paint(self, painter: QPainter, option, index) -> None:
        row: FileRow | None = index.data(ROLE_ROW)
        if row is None:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        cell = option.rect.adjusted(3, 3, -3, -3)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        path = QPainterPath()
        path.addRoundedRect(cell, 8, 8)
        painter.fillPath(path, QColor("#24406e") if selected else QColor("#1a2029") if hovered else QColor("#13171d"))
        imageRect = QRect(cell.left() + 3, cell.top() + 3, cell.width() - 6, self.tile)
        pix = self.broker.pixmapFor(row)
        if pix is not None and not pix.isNull():
            scaled = pix.size().scaled(imageRect.size(), Qt.KeepAspectRatio)
            target = QRect(0, 0, scaled.width(), scaled.height())
            target.moveCenter(imageRect.center())
            painter.drawPixmap(target, pix)
            if row.kind == KIND_VIDEO:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(0, 0, 0, 150))
                badge = QRect(target.left() + 6, target.bottom() - 24, 30, 18)
                painter.drawRoundedRect(badge, 4, 4)
                painter.setPen(QColor("#ffffff"))
                painter.drawText(badge, Qt.AlignCenter, "▶")
        else:
            drawPlaceholder(painter, imageRect, row)
        statusColor = STATUS_COLORS.get(row.status)
        if statusColor is not None:
            painter.setPen(QPen(statusColor, 3))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(cell.adjusted(1, 1, -1, -1), 8, 8)
        if row.starred:
            painter.setPen(QColor("#f2c94c"))
            painter.drawText(imageRect.adjusted(0, 4, -8, 0), Qt.AlignTop | Qt.AlignRight, "★")
        metrics = option.fontMetrics
        textRect = QRect(cell.left() + 6, imageRect.bottom() + 4, cell.width() - 12, 16)
        painter.setPen(QColor("#d7dce4"))
        painter.drawText(textRect, Qt.AlignLeft | Qt.AlignVCenter,
                         metrics.elidedText(row.name, Qt.ElideMiddle, textRect.width()))
        painter.setPen(QColor("#8a95a8"))
        painter.drawText(textRect.translated(0, 15), Qt.AlignLeft | Qt.AlignVCenter, formatExactBytes(row.size))
        painter.restore()


class GridView(QListView):
    def __init__(self, model: FileTableModel, broker: ThumbBroker, parent=None):
        super().__init__(parent)
        self.broker = broker
        self.fileModel = model
        self.setModel(model)
        self.setModelColumn(0)
        self.setViewMode(QListView.IconMode)
        self.setResizeMode(QListView.Adjust)
        self.setMovement(QListView.Static)
        self.setUniformItemSizes(True)
        self.setLayoutMode(QListView.Batched)
        self.setBatchSize(1000)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setMouseTracking(True)
        self.setSpacing(2)
        self.gridDelegate = GridDelegate(broker, self)
        self.setItemDelegate(self.gridDelegate)
        enableDragOut(self)
        self.setTileSize(GRID_DEFAULT)
        broker.thumbReady.connect(self.onThumbReady)
        self.prefetchTimer = QTimer(self)
        self.prefetchTimer.setSingleShot(True)
        self.prefetchTimer.setInterval(120)
        self.prefetchTimer.timeout.connect(self.prefetchAhead)
        self.verticalScrollBar().valueChanged.connect(lambda _v: self.prefetchTimer.start())

    def setTileSize(self, tile: int) -> None:
        tile = max(GRID_MIN, min(GRID_MAX, tile))
        self.gridDelegate.tile = tile
        self.setGridSize(QSize(tile + 12, tile + TEXT_BAND))
        self.verticalScrollBar().setSingleStep(max(20, tile // 3))
        self.scheduleDelayedItemsLayout()
        self.viewport().update()

    def onThumbReady(self, fileId: int) -> None:
        if not self.isVisible():
            return
        row = self.fileModel.rowForId(fileId)
        if row is not None:
            self.update(self.fileModel.index(row, 0))

    def visibleRowRange(self) -> tuple[int, int]:
        first = self.indexAt(QPoint(8, 8))
        last = self.indexAt(QPoint(self.viewport().width() - 8, self.viewport().height() - 8))
        start = first.row() if first.isValid() else 0
        end = last.row() if last.isValid() else min(self.fileModel.rowCount() - 1, start + 200)
        return start, end

    def prefetchAhead(self) -> None:
        if self.broker.prefetchPaused or not self.isVisible():
            return
        start, end = self.visibleRowRange()
        span = max(1, end - start + 1)
        stop = min(self.fileModel.rowCount(), end + 1 + span * PREFETCH_SCREENS)
        rows = [r for r in (self.fileModel.rowAt(i) for i in range(end + 1, stop)) if r is not None]
        self.broker.prefetch(rows)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.prefetchTimer.start()
