"""Thumbnail grid view and the shared ThumbBroker.

Photos decode on a process pool (one worker per spare core). Videos run on a
separate, small, bounded thread pool so a batch of slow videos can never
starve photo tiles (the old "multi-video stall"):

* viewport priority: visible tiles are served first, then the next screens;
* coalescing: on scroll, pending jobs for tiles that left the viewport are
  dropped, and each queue is capped so fast scrolling never builds a backlog;
* persistent ThumbIndex: unchanged videos (and known-corrupt ones) are never
  extracted twice, and their durations show instantly;
* RSS guard: above 1.5 GB prefetch stops and video extraction drops to one
  job at a time; a user toggle pauses video thumbnails entirely.

Decoded pixmaps live in a 512-1024 MB byte-budget LRU.
"""
from __future__ import annotations

import os
import time
from collections import OrderedDict
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QObject, QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QPolygon
from PySide6.QtWidgets import QAbstractItemView, QListView, QStyle, QStyledItemDelegate, QWidget

import Thumbnails
from Actions import formatExactBytes
from DB import KIND_PHOTO, KIND_VIDEO, STATUS_DELETE, STATUS_KEEP, FileRow, PhotoDB
from Scanner import formatDuration, readVideoDuration
from UI import Theme
from UI.ReviewTable import ROLE_ROW, FileTableModel, enableDragOut

GRID_MIN, GRID_MAX, GRID_DEFAULT = 96, 320, 180
WANTED_LIMIT = 4000
VIDEO_WANTED_LIMIT = Thumbnails.VIDEO_CONCURRENCY * 8  # small cap = natural coalescing while scrolling
PREFETCH_SCREENS = 2
VIDEO_PREFETCH_SCREENS = 1
TILE_GAP = 10  # space around each uniform square tile (name / size appear on hover only)
TILE_RADIUS = 10
STATUS_DOT_TOKENS = {STATUS_KEEP: "good", STATUS_DELETE: "danger"}
VIDEO_LABELS = {Thumbnails.STATE_FAILED: "Unreadable", Thumbnails.STATE_TIMEOUT: "Too slow — skipped",
                Thumbnails.STATE_NO_TOOL: "No preview"}


class ThumbBroker(QObject):
    thumbReady = Signal(int)
    refreshAll = Signal()
    resultArrived = Signal(int, object)
    videoArrived = Signal(int, object, object)
    durationArrived = Signal(int, object)

    def __init__(self, db: PhotoDB, cacheBudget: int = Thumbnails.PIXMAP_CACHE_DEFAULT, parent=None):
        super().__init__(parent)
        self.db = db
        self.cache = Thumbnails.ByteLRU(Thumbnails.clampCacheBudget(cacheBudget),
                                        costFn=lambda pix: max(1, pix.width() * pix.height() * 4))
        self.thumbRoot = str(Thumbnails.thumbsDir())
        self.index = Thumbnails.ThumbIndex(Path(self.thumbRoot))
        # photos
        self.workers = max(1, (os.cpu_count() or 4) - 1)
        self.executor: Executor = self.makeExecutor()
        self.maxInflight = self.workers * 2
        self.inflight: set[int] = set()
        self.wanted: OrderedDict[int, tuple] = OrderedDict()
        self.failed: set[int] = set()
        # videos
        self.videoExecutor = ThreadPoolExecutor(max_workers=Thumbnails.VIDEO_CONCURRENCY, thread_name_prefix="vthumb")
        self.metaExecutor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="vmeta")
        self.videoInflight: set[int] = set()
        self.videoWanted: OrderedDict[int, tuple] = OrderedDict()
        self.videoStates: dict[int, str] = {}
        self.durations: dict[int, float | None] = {}
        self.metaPending: set[int] = set()
        self.videoPaused = False
        # scheduling
        self.visibleIds: set[int] = set()
        self.pinnedId: int | None = None
        self.stripIds: set[int] = set()  # timeline filmstrip samples (kept queued at the lowest priority)
        self.pumping = False         # re-entrancy guards: spawning a pool worker on Windows can pump window
        self.pumpingVideo = False    # messages, and a nested paint must never re-enter executor.submit
        self.pumpScheduled = False
        self.prefetchPaused = False
        self.closed = False
        self.pendingDims: list[tuple[int, int, int]] = []
        self.resultArrived.connect(self.onResult, Qt.QueuedConnection)
        self.videoArrived.connect(self.onVideoResult, Qt.QueuedConnection)
        self.durationArrived.connect(self.onDuration, Qt.QueuedConnection)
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
        if self.closed:
            return
        self.closed = True
        self.dimsTimer.stop()
        self.flushDimensions()
        self.wanted.clear()
        self.videoWanted.clear()
        self.executor.shutdown(wait=False, cancel_futures=True)
        self.videoExecutor.shutdown(wait=False, cancel_futures=True)
        self.metaExecutor.shutdown(wait=False, cancel_futures=True)
        self.index.close()

    # ------------------------------------------------------------- requests
    def pixmapFor(self, row: FileRow, request: bool = True) -> QPixmap | None:
        pix = self.cache.get(row.id)
        if pix is not None:
            return pix
        if row.kind == KIND_VIDEO:
            return self.videoPixmap(row, request)
        if not request or row.kind != KIND_PHOTO or row.id in self.failed:
            return None
        diskPath = Thumbnails.thumbPathFor(row.path, row.size, row.mtime, Path(self.thumbRoot))
        if diskPath.exists() and row.width:
            pix = self.loadPixmap(row.id, diskPath)
            if pix is not None:
                return pix
        self.enqueue(row, front=False)
        return None

    def stripPixmap(self, row: FileRow) -> QPixmap | None:
        """Filmstrip sample: memory or disk thumb, else a lowest-priority photo request (never a video extraction)."""
        pix = self.cache.get(row.id)
        if pix is not None:
            return pix
        if row.kind == KIND_VIDEO:
            return self.videoPixmap(row, request=False)
        if row.kind != KIND_PHOTO or row.id in self.failed or self.closed:
            return None
        diskPath = Thumbnails.thumbPathFor(row.path, row.size, row.mtime, Path(self.thumbRoot))
        if diskPath.exists():
            return self.loadPixmap(row.id, diskPath)
        if not self.prefetchPaused:
            self.enqueue(row, front=True)
        return None

    def loadPixmap(self, fileId: int, path: Path | str) -> QPixmap | None:
        image = QImage(str(path))
        if image.isNull():
            return None
        pix = QPixmap.fromImage(image)
        self.cache.put(fileId, pix)
        return pix

    def videoPixmap(self, row: FileRow, request: bool) -> QPixmap | None:
        entry = self.index.get(row.path, row.size, row.mtime)
        if entry is not None:
            if entry["durationS"] is not None:
                self.durations[row.id] = entry["durationS"]
            if entry["state"] == Thumbnails.STATE_OK:
                thumbFile = self.index.thumbFile(entry)
                if thumbFile is not None and thumbFile.exists():
                    return self.loadPixmap(row.id, thumbFile)
            elif entry["state"] in VIDEO_LABELS:
                self.videoStates[row.id] = entry["state"]
                return None  # known bad and unchanged: never retried
        if not request or self.closed:
            return None
        self.requestDuration(row)
        if not self.videoPaused:
            self.enqueueVideo(row, front=False)
        return None

    def requestDuration(self, row: FileRow) -> None:
        if row.id in self.durations or row.id in self.metaPending or self.closed:
            return
        self.metaPending.add(row.id)
        try:
            future = self.metaExecutor.submit(readVideoDuration, row.path)
        except RuntimeError:
            self.metaPending.discard(row.id)
            return
        future.add_done_callback(lambda f, fid=row.id: self.durationArrived.emit(fid, f))

    def onDuration(self, fileId: int, future) -> None:
        self.metaPending.discard(fileId)
        try:
            value = future.result()
        except Exception:  # noqa: BLE001 - unreadable header just means no duration badge
            value = None
        if fileId not in self.durations or value is not None:
            self.durations[fileId] = value
        self.thumbReady.emit(fileId)

    def prefetch(self, rows: list[FileRow], videoRows: list[FileRow] | None = None) -> None:
        if self.prefetchPaused:
            return
        for row in rows:
            if row.id not in self.cache and row.kind == KIND_PHOTO and row.id not in self.failed:
                self.enqueue(row, front=True)
        if self.videoPaused:
            return
        for row in videoRows or []:
            if row.id not in self.cache and row.id not in self.videoStates \
                    and self.index.get(row.path, row.size, row.mtime) is None:
                self.enqueueVideo(row, front=True)

    def retarget(self, visibleIds: set[int], aheadRows: list[FileRow], videoAheadRows: list[FileRow]) -> None:
        """Viewport changed: drop queued work that scrolled away, then queue the next screens."""
        self.visibleIds = set(visibleIds)
        if self.pinnedId is not None:
            self.visibleIds.add(self.pinnedId)
        keep = self.visibleIds | self.stripIds | {r.id for r in aheadRows} | {r.id for r in videoAheadRows}
        for queue in (self.wanted, self.videoWanted):
            for fileId in [i for i in queue if i not in keep]:
                del queue[fileId]
        self.prefetch(aheadRows, videoAheadRows)
        self.pumpVideo()

    def pin(self, fileId: int | None) -> None:
        """Keep the inspector's current file at visible priority."""
        self.pinnedId = fileId
        if fileId is not None:
            self.visibleIds.add(fileId)

    # ---------------------------------------------------------------- photos
    def enqueue(self, row: FileRow, front: bool) -> None:
        if row.id in self.inflight or self.closed:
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
        self.schedulePump()

    def schedulePump(self) -> None:
        """Coalesce queue work into one event-loop turn; requests usually come from paint()."""
        if not self.pumpScheduled and not self.closed:
            self.pumpScheduled = True
            QTimer.singleShot(0, self.runScheduledPump)

    def runScheduledPump(self) -> None:
        self.pumpScheduled = False
        self.pump()
        self.pumpVideo()

    def pump(self) -> None:
        if self.pumping:
            return
        self.pumping = True
        try:
            self.pumpPhotos()
        finally:
            self.pumping = False

    def pumpPhotos(self) -> None:
        while self.wanted and len(self.inflight) < self.maxInflight and not self.closed:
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
            self.loadPixmap(fileId, thumbPath)
            if width and height:
                self.pendingDims.append((fileId, width, height))
        else:
            self.failed.add(fileId)
        self.thumbReady.emit(fileId)
        self.pump()

    # ---------------------------------------------------------------- videos
    def enqueueVideo(self, row: FileRow, front: bool) -> None:
        if row.id in self.videoInflight or self.closed:
            return
        args = (row.path, row.size, row.mtime, self.thumbRoot, Thumbnails.THUMB_SIZE, Thumbnails.VIDEO_TIMEOUT_S,
                self.durations.get(row.id))
        if row.id in self.videoWanted:
            if not front:
                self.videoWanted.move_to_end(row.id)
        else:
            self.videoWanted[row.id] = args
            if front:
                self.videoWanted.move_to_end(row.id, last=False)
        while len(self.videoWanted) > VIDEO_WANTED_LIMIT:
            self.videoWanted.popitem(last=False)  # oldest request = furthest scrolled away
        self.schedulePump()

    def videoLimit(self) -> int:
        return 1 if self.prefetchPaused else Thumbnails.VIDEO_CONCURRENCY

    def nextVideoId(self) -> int:
        for fileId in reversed(self.videoWanted):
            if fileId in self.visibleIds:
                return fileId
        return next(reversed(self.videoWanted))

    def pumpVideo(self) -> None:
        if self.pumpingVideo:
            return
        self.pumpingVideo = True
        try:
            self.pumpVideos()
        finally:
            self.pumpingVideo = False

    def pumpVideos(self) -> None:
        while self.videoWanted and not self.videoPaused and not self.closed \
                and len(self.videoInflight) < self.videoLimit():
            fileId = self.nextVideoId()
            args = self.videoWanted.pop(fileId)
            self.videoInflight.add(fileId)
            try:
                future = self.videoExecutor.submit(Thumbnails.generateVideoThumb, *args)
            except RuntimeError:
                self.videoInflight.discard(fileId)
                return
            key = (args[0], args[1], args[2])
            future.add_done_callback(lambda f, fid=fileId, k=key: self.videoArrived.emit(fid, k, f))

    def onVideoResult(self, fileId: int, key: tuple, future) -> None:
        self.videoInflight.discard(fileId)
        if self.closed:
            return
        try:
            result: Thumbnails.VideoThumbResult = future.result()
        except Exception as exc:  # noqa: BLE001
            result = Thumbnails.VideoThumbResult(None, Thumbnails.STATE_FAILED, "", None, str(exc)[:300])
        self.index.put(*key, result)
        if result.durationS is not None:
            self.durations[fileId] = result.durationS
        if result.state == Thumbnails.STATE_OK and result.thumbPath:
            self.loadPixmap(fileId, result.thumbPath)
            self.videoStates.pop(fileId, None)
        else:
            self.videoStates[fileId] = result.state
        self.thumbReady.emit(fileId)
        self.pumpVideo()

    def videoInfo(self, row: FileRow) -> tuple[float | None, str]:
        """(durationS, status text) for drawing a video tile that has no frame yet."""
        duration = self.durations.get(row.id)
        state = self.videoStates.get(row.id)
        if state in VIDEO_LABELS:
            return duration, VIDEO_LABELS[state]
        if self.videoPaused:
            return duration, "Thumbs paused"
        if row.id in self.videoInflight:
            return duration, "Extracting…"
        return duration, "Queued…" if row.id in self.videoWanted else ""

    def setVideoPaused(self, paused: bool) -> None:
        self.videoPaused = paused
        if paused:
            self.videoWanted.clear()
        else:
            self.pumpVideo()
        self.refreshAll.emit()  # repaint: placeholders change text and resumed tiles re-request

    def videoStats(self) -> tuple[int, int]:
        return len(self.videoInflight), len(self.videoWanted)

    # ------------------------------------------------------------ housekeeping
    def flushDimensions(self) -> None:
        if not self.pendingDims:
            return
        items, self.pendingDims = self.pendingDims, []
        with self.db.transaction() as cur:
            cur.executemany("UPDATE files SET width=?, height=? WHERE id=?", [(w, h, i) for i, w, h in items])

    def setPrefetchPaused(self, paused: bool) -> None:
        """RSS guard: stop speculative work and throttle video extraction to one job."""
        self.prefetchPaused = paused
        if paused:
            self.wanted = OrderedDict((k, v) for k, v in self.wanted.items() if k in self.visibleIds)
            self.videoWanted = OrderedDict((k, v) for k, v in self.videoWanted.items() if k in self.visibleIds)
        else:
            self.pump()
            self.pumpVideo()

    def forget(self, ids) -> None:
        for fileId in ids:
            self.cache.discard(fileId)
            self.wanted.pop(fileId, None)
            self.videoWanted.pop(fileId, None)


def drawCropped(painter: QPainter, target: QRect, pix: QPixmap) -> None:
    """Fill *target* with *pix* (centre crop, like object-fit: cover) so every tile is uniform."""
    if pix.width() <= 0 or pix.height() <= 0:
        return
    scale = max(target.width() / pix.width(), target.height() / pix.height())
    srcW, srcH = target.width() / scale, target.height() / scale
    source = QRectF((pix.width() - srcW) / 2, (pix.height() - srcH) / 2, srcW, srcH)
    painter.drawPixmap(QRectF(target), pix, source)


def drawBadge(painter: QPainter, rect: QRect, text: str, alignRight: bool) -> None:
    """Dark translucent pill in the bottom corner of *rect* (video duration tag)."""
    font = QFont(painter.font())
    font.setPointSizeF(8)
    font.setBold(True)
    painter.setFont(font)
    metrics = painter.fontMetrics()
    width = metrics.horizontalAdvance(text) + 14
    badge = QRect(rect.right() - width - 7 if alignRight else rect.left() + 7, rect.bottom() - 26, width, 19)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(8, 10, 14, 175))
    painter.drawRoundedRect(badge, 6, 6)
    painter.setPen(QColor("#FFFFFF"))
    painter.drawText(badge, Qt.AlignCenter, text)
    painter.setBrush(Qt.NoBrush)


def drawStatusDot(painter: QPainter, rect: QRect, status: str) -> None:
    token = STATUS_DOT_TOKENS.get(status)
    if token is None:
        return
    center = QPoint(rect.right() - 13, rect.top() + 13)
    painter.setPen(QPen(QColor(255, 255, 255, 230), 2))
    painter.setBrush(Theme.color(token))
    painter.drawEllipse(center, 6, 6)
    painter.setBrush(Qt.NoBrush)


def drawStar(painter: QPainter, rect: QRect) -> None:
    badge = QRect(rect.left() + 6, rect.top() + 6, 22, 22)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(8, 10, 14, 120))
    painter.drawEllipse(badge)
    font = QFont(painter.font())
    font.setPointSizeF(10)
    painter.setFont(font)
    painter.setPen(Theme.color("star"))
    painter.drawText(badge, Qt.AlignCenter, "★")
    painter.setBrush(Qt.NoBrush)


def drawPlaceholder(painter: QPainter, rect: QRect, row: FileRow, duration: float | None = None,
                    status: str = "") -> None:
    painter.fillRect(rect, Theme.color("tile"))
    painter.setPen(QPen(Theme.color("placeholder")))
    if row.kind == KIND_VIDEO:
        cx, cy, r = rect.center().x(), rect.center().y() - 6, max(10, rect.width() // 9)
        painter.setPen(Qt.NoPen)
        painter.setBrush(Theme.color("border"))
        painter.drawEllipse(QPoint(cx, cy), r * 2, r * 2)
        painter.setBrush(Theme.color("placeholder"))
        painter.drawPolygon(QPolygon([QPoint(cx - r // 2, cy - r), QPoint(cx - r // 2, cy + r), QPoint(cx + r, cy)]))
        painter.setBrush(Qt.NoBrush)
        tag = QRect(rect.left() + 7, rect.top() + 7, 50, 18)
        painter.setPen(Qt.NoPen)
        painter.setBrush(Theme.color("accent"))
        painter.drawRoundedRect(tag, 5, 5)
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(tag, Qt.AlignCenter, row.ext.lstrip(".").upper()[:5] or "VIDEO")
        if duration:
            drawBadge(painter, rect, "▶ " + formatDuration(duration), alignRight=False)
        if status:
            painter.setPen(Theme.color("dangerText") if status in VIDEO_LABELS.values() else Theme.color("textMuted"))
            painter.drawText(rect.adjusted(0, 0, 0, -32), Qt.AlignHCenter | Qt.AlignBottom, status)
    else:
        font = QFont(painter.font())
        font.setBold(True)
        font.setPointSize(max(9, rect.width() // 10))
        painter.setFont(font)
        painter.drawText(rect, Qt.AlignCenter, row.ext.lstrip(".").upper() or "FILE")


def drawHoverCaption(painter: QPainter, rect: QRect, row: FileRow, baseFont: QFont) -> None:
    """Hover-only overlay: file name and exact size on a bottom gradient."""
    band = QRect(rect.left(), rect.bottom() - 46, rect.width(), 46)
    gradient = QLinearGradient(band.topLeft(), band.bottomLeft())
    gradient.setColorAt(0.0, QColor(0, 0, 0, 0))
    gradient.setColorAt(1.0, QColor(0, 0, 0, 200))
    painter.fillRect(band, gradient)
    font = QFont(baseFont)
    font.setPointSizeF(8.5)
    font.setBold(True)
    painter.setFont(font)
    metrics = painter.fontMetrics()
    textRect = QRect(band.left() + 8, band.top() + 12, band.width() - 16, 16)
    painter.setPen(QColor("#FFFFFF"))
    painter.drawText(textRect, Qt.AlignLeft | Qt.AlignVCenter, metrics.elidedText(row.name, Qt.ElideMiddle, textRect.width()))
    font.setBold(False)
    font.setPointSizeF(8)
    painter.setFont(font)
    painter.setPen(QColor(255, 255, 255, 200))
    painter.drawText(textRect.translated(0, 15), Qt.AlignLeft | Qt.AlignVCenter, formatExactBytes(row.size))


class GridDelegate(QStyledItemDelegate):
    def __init__(self, broker: ThumbBroker, parent=None):
        super().__init__(parent)
        self.broker = broker
        self.tile = GRID_DEFAULT

    def sizeHint(self, option, index) -> QSize:
        return QSize(self.tile + TILE_GAP, self.tile + TILE_GAP)

    def paint(self, painter: QPainter, option, index) -> None:
        row: FileRow | None = index.data(ROLE_ROW)
        if row is None:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        half = TILE_GAP // 2
        cell = option.rect.adjusted(half, half, -half, -half)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(cell), TILE_RADIUS, TILE_RADIUS)
        painter.setClipPath(clip)
        painter.fillRect(cell, Theme.color("tile"))
        pix = self.broker.pixmapFor(row)
        if pix is not None and not pix.isNull():
            drawCropped(painter, cell, pix)
            if row.kind == KIND_VIDEO:
                duration = self.broker.durations.get(row.id)
                drawBadge(painter, cell, f"▶ {formatDuration(duration)}" if duration else "▶", alignRight=False)
        elif row.kind == KIND_VIDEO:
            drawPlaceholder(painter, cell, row, *self.broker.videoInfo(row))
        else:
            drawPlaceholder(painter, cell, row)
        if hovered:
            drawHoverCaption(painter, cell, row, option.font)
        painter.setClipping(False)
        drawStatusDot(painter, cell, row.status)
        if row.starred:
            drawStar(painter, cell)
        if selected:
            painter.setPen(QPen(Theme.color("accent"), 3))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(QRectF(cell).adjusted(1.5, 1.5, -1.5, -1.5), TILE_RADIUS, TILE_RADIUS)
        elif hovered:
            painter.setPen(QPen(Theme.color("borderStrong"), 1))
            painter.drawRoundedRect(QRectF(cell).adjusted(0.5, 0.5, -0.5, -0.5), TILE_RADIUS, TILE_RADIUS)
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
        self.setSpacing(0)
        self.setContentsMargins(0, 0, 0, 0)
        self.setViewportMargins(8, 8, 0, 0)
        self.gridDelegate = GridDelegate(broker, self)
        self.setItemDelegate(self.gridDelegate)
        enableDragOut(self)
        self.setTileSize(GRID_DEFAULT)
        broker.thumbReady.connect(self.onThumbReady)
        broker.refreshAll.connect(self.viewport().update)
        self.prefetchTimer = QTimer(self)
        self.prefetchTimer.setSingleShot(True)
        self.prefetchTimer.setInterval(90)
        self.prefetchTimer.timeout.connect(self.prefetchAhead)
        self.verticalScrollBar().valueChanged.connect(lambda _v: self.prefetchTimer.start())
        model.modelReset.connect(self.prefetchTimer.start)

    def setTileSize(self, tile: int) -> None:
        tile = max(GRID_MIN, min(GRID_MAX, tile))
        self.gridDelegate.tile = tile
        self.setGridSize(QSize(tile + TILE_GAP, tile + TILE_GAP))
        self.verticalScrollBar().setSingleStep(max(20, tile // 3))
        self.scheduleDelayedItemsLayout()
        self.viewport().update()
        if hasattr(self, "prefetchTimer"):  # setTileSize also runs once from __init__, before the timer exists
            self.prefetchTimer.start()

    def onThumbReady(self, fileId: int) -> None:
        if not self.isVisible():
            return
        row = self.fileModel.rowForId(fileId)
        if row is not None:
            self.update(self.fileModel.index(row, 0))

    def visibleRowRange(self) -> tuple[int, int]:
        """First and last model rows whose tiles intersect the viewport (empty space in the grid is ignored)."""
        total = self.fileModel.rowCount()
        if total == 0:
            return 0, -1
        height = self.viewport().height()
        probeX = max(4, self.gridSize().width() // 2)
        start = 0
        for y in range(4, max(8, min(self.gridSize().height() * 2, height)), 8):
            index = self.indexAt(QPoint(probeX, y))
            if index.isValid():
                start = index.row()
                break
        while start > 0 and self.visualRect(self.fileModel.index(start - 1, 0)).bottom() >= 0:
            start -= 1
        end = start
        while end + 1 < total and self.visualRect(self.fileModel.index(end + 1, 0)).top() < height:
            end += 1
        return start, end

    def prefetchAhead(self) -> None:
        """Tell the broker what is on screen (priority + coalescing) and what comes next (prefetch)."""
        if not self.isVisible() or self.fileModel.rowCount() == 0:
            return
        start, end = self.visibleRowRange()
        visibleIds = {fid for fid in (self.fileModel.fileId(i) for i in range(start, end + 1)) if fid is not None}
        span = max(1, end - start + 1)
        total = self.fileModel.rowCount()
        aheadRows: list[FileRow] = []
        videoAhead: list[FileRow] = []
        if not self.broker.prefetchPaused:
            stop = min(total, end + 1 + span * PREFETCH_SCREENS)
            videoStop = min(total, end + 1 + span * VIDEO_PREFETCH_SCREENS)
            for i in range(end + 1, stop):
                row = self.fileModel.rowAt(i)
                if row is None:
                    continue
                if row.kind == KIND_VIDEO:
                    if i < videoStop:
                        videoAhead.append(row)
                else:
                    aheadRows.append(row)
        self.broker.retarget(visibleIds, aheadRows, videoAhead)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.prefetchTimer.start()


class TimelineStrip(QWidget):
    """Bottom filmstrip scrubber over the current list (scope + filter + sort) with date markers.

    Lazy by design: only about width / 44 evenly spaced rows are read and drawn,
    using cached / on-disk thumbnails or lowest-priority photo requests, so a
    500k-file library costs the same as a 50-file one. Click or drag to scrub.
    """

    rowPicked = Signal(int)
    THUMB, GAP, MARGIN = 40, 4, 12

    def __init__(self, model: FileTableModel, broker: ThumbBroker, parent=None):
        super().__init__(parent)
        self.model = model
        self.broker = broker
        self.samples: list[int] = []
        self.currentRow = -1
        self.lastPicked = -1
        self.setFixedHeight(80)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Timeline: click or drag to scrub through the current list")
        self.resampleTimer = QTimer(self)
        self.resampleTimer.setSingleShot(True)
        self.resampleTimer.setInterval(120)
        self.resampleTimer.timeout.connect(self.resample)
        for signal in (model.modelReset, model.rowsRemoved, model.rowsInserted):
            signal.connect(self.resampleTimer.start)
        broker.thumbReady.connect(self.onThumbReady)

    def slotCount(self) -> int:
        return max(1, (self.width() - 2 * self.MARGIN + self.GAP) // (self.THUMB + self.GAP))

    def resample(self) -> None:
        total = self.model.rowCount()
        slots = self.slotCount()
        if total <= slots:
            self.samples = list(range(total))
        else:
            self.samples = sorted({round(i * (total - 1) / (slots - 1)) for i in range(slots)}) if slots > 1 else [0]
        self.broker.stripIds = {fid for fid in (self.model.fileId(r) for r in self.samples) if fid is not None}
        self.update()

    def onThumbReady(self, fileId: int) -> None:
        if self.isVisible() and fileId in self.broker.stripIds:
            self.update()

    def setCurrentRow(self, row: int) -> None:
        if row != self.currentRow:
            self.currentRow = row
            self.update()

    def sampleRect(self, slot: int) -> QRect:
        return QRect(self.MARGIN + slot * (self.THUMB + self.GAP), 9, self.THUMB, self.THUMB)

    def activeSlot(self) -> int:
        """Slot whose span of rows contains the current row."""
        active = -1
        for slot, row in enumerate(self.samples):
            if row <= self.currentRow:
                active = slot
        return active

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.fillRect(self.rect(), Theme.color("surface"))
        painter.setPen(QPen(Theme.color("border"), 1))
        painter.drawLine(0, 0, self.width(), 0)
        if not self.samples:
            painter.setPen(Theme.color("textFaint"))
            painter.drawText(self.rect(), Qt.AlignCenter, "Timeline appears when the current view has files")
            return
        font = QFont(self.font())
        font.setPointSizeF(8)
        active = self.activeSlot()
        lastLabel, lastLabelX = "", -1000
        for slot, rowIndex in enumerate(self.samples):
            rect = self.sampleRect(slot)
            row = self.model.rowAt(rowIndex)
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(rect), 6, 6)
            painter.setClipPath(clip)
            painter.fillRect(rect, Theme.color("tile"))
            pix = self.broker.stripPixmap(row) if row is not None else None
            if pix is not None and not pix.isNull():
                drawCropped(painter, rect, pix)
            painter.setClipping(False)
            if row is not None and row.status in STATUS_DOT_TOKENS:
                painter.setPen(Qt.NoPen)
                painter.setBrush(Theme.color(STATUS_DOT_TOKENS[row.status]))
                painter.drawEllipse(QPoint(rect.right() - 5, rect.top() + 5), 3, 3)
                painter.setBrush(Qt.NoBrush)
            if slot == active:
                painter.setPen(QPen(Theme.color("accent"), 2))
                painter.drawRoundedRect(QRectF(rect).adjusted(1, 1, -1, -1), 6, 6)
            if row is not None:
                label = time.strftime("%b %d", time.localtime(row.mtime)) if row.mtime else ""
                if label and label != lastLabel and rect.left() - lastLabelX >= 50:
                    painter.setFont(font)
                    painter.setPen(Theme.color("textMuted"))
                    painter.drawText(QRect(rect.left() - 4, rect.bottom() + 5, 60, 16), Qt.AlignLeft | Qt.AlignVCenter, label)
                    painter.setPen(QPen(Theme.color("borderStrong"), 1))
                    painter.drawLine(rect.left(), rect.bottom() + 3, rect.left(), rect.bottom() + 6)
                    lastLabel, lastLabelX = label, rect.left()

    def rowAtX(self, x: int) -> int:
        total = self.model.rowCount()
        if total == 0:
            return -1
        span = max(1, self.slotCount() * (self.THUMB + self.GAP) - self.GAP)
        if total <= self.slotCount():
            slot = (x - self.MARGIN) // (self.THUMB + self.GAP)
            return max(0, min(total - 1, slot))
        fraction = min(1.0, max(0.0, (x - self.MARGIN) / span))
        return round(fraction * (total - 1))

    def pick(self, x: int) -> None:
        row = self.rowAtX(x)
        if row >= 0 and row != self.lastPicked:
            self.lastPicked = row
            self.rowPicked.emit(row)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.lastPicked = -1
            self.pick(int(event.position().x()))

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.LeftButton:
            self.pick(int(event.position().x()))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.resampleTimer.start()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.resampleTimer.start()
