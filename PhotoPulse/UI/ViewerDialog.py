"""PhotoPulse Lightbox: built-in, non-modal photo / video viewer with triage keys.

Navigation follows the main window's current filter / sort / folder scope
(FileTableModel order) - Left / Right walk it like a doubly linked list.

Memory: the cached grid thumbnail is shown instantly; the full-resolution
frame is decoded on a worker thread (capped at 2x the screen's long edge so a
100 MP file never costs more than ~100 MB). At most three decoded images are
alive at once: previous, current and next. Everything else is released on
every switch.
"""
from __future__ import annotations

import os

from PySide6.QtCore import QObject, QPointF, QRectF, QRunnable, QSize, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QGuiApplication, QImage, QImageReader, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QHBoxLayout, QLabel, QPushButton, QSlider, QStackedWidget, QToolButton, QVBoxLayout,
    QWidget,
)

import Actions
from DB import KIND_PHOTO, KIND_VIDEO, STATUS_DELETE, STATUS_KEEP, FileRow
from Scanner import formatDuration
from UI.GridView import ThumbBroker

HEIF_EXTS = frozenset({".heic", ".heif", ".avif"})
DECODE_SCREEN_FACTOR = 2.0
ZOOM_MIN, ZOOM_MAX, ZOOM_STEP = 0.05, 8.0, 1.25
STATUS_BADGES = {STATUS_KEEP: ("KEEP", "#1f7a46"), STATUS_DELETE: ("DELETE", "#9b2633"),
                 "unreviewed": ("UNREVIEWED", "#3a4557")}

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
    from PySide6.QtMultimediaWidgets import QVideoWidget
    HAS_MULTIMEDIA = True
except ImportError:  # trimmed PySide6 builds without the multimedia add-on
    HAS_MULTIMEDIA = False


def pillowDecode(path: str, maxEdge: int) -> QImage:
    """Fallback decoder for formats Qt cannot read (HEIC/HEIF/AVIF via pillow-heif, unusual TIFFs...)."""
    try:
        from PIL import Image, ImageOps
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except ImportError:
            pass
        with Image.open(path) as img:
            img.draft("RGB", (maxEdge, maxEdge))
            img = ImageOps.exif_transpose(img)
            if max(img.size) > maxEdge:
                img.thumbnail((maxEdge, maxEdge), Image.Resampling.LANCZOS)
            img = img.convert("RGBA")
            data = img.tobytes("raw", "RGBA")
            return QImage(data, img.width, img.height, img.width * 4, QImage.Format_RGBA8888).copy()
    except Exception:  # noqa: BLE001 - undecodable file: the viewer keeps the thumbnail and says so
        return QImage()


def decodeImage(path: str, maxEdge: int) -> QImage:
    """Full-resolution decode (EXIF-rotated), downscaled during decode only if larger than *maxEdge*."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in HEIF_EXTS:
        reader = QImageReader(path)
        reader.setAutoTransform(True)
        size = reader.size()
        if size.isValid() and max(size.width(), size.height()) > maxEdge:
            reader.setScaledSize(size.scaled(QSize(maxEdge, maxEdge), Qt.KeepAspectRatio))
        image = reader.read()
        if not image.isNull():
            return image
    image = pillowDecode(path, maxEdge)
    if image.isNull() and ext in HEIF_EXTS:
        image = shellDecode(path, maxEdge)
    return image


def shellDecode(path: str, maxEdge: int) -> QImage:
    """HEIC without pillow-heif: let the Windows HEIF extension render it (capped at 2560 px)."""
    import Thumbnails

    picture = Thumbnails.shellThumbnail(path, min(maxEdge, 2560), cacheOnly=False)
    if picture is None:
        return QImage()
    picture = picture.convert("RGBA")
    data = picture.tobytes("raw", "RGBA")
    return QImage(data, picture.width, picture.height, picture.width * 4, QImage.Format_RGBA8888).copy()


class DecodeSignals(QObject):
    decoded = Signal(int, QImage)


class DecodeJob(QRunnable):
    def __init__(self, fileId: int, path: str, maxEdge: int, signals: DecodeSignals):
        super().__init__()
        self.fileId, self.path, self.maxEdge, self.signals = fileId, path, maxEdge, signals
        self.setAutoDelete(True)

    def run(self) -> None:
        self.signals.decoded.emit(self.fileId, decodeImage(self.path, self.maxEdge))


class ImageCanvas(QWidget):
    """Fit-to-window or zoomed image with drag-to-pan and wheel zoom."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pixmap = QPixmap()
        self.isPreview = False
        self.zoom: float | None = None  # None = fit to window
        self.offset = QPointF(0, 0)
        self.dragStart: QPointF | None = None
        self.message = ""
        self.setMouseTracking(True)
        self.setMinimumSize(320, 240)

    def setImage(self, pixmap: QPixmap, isPreview: bool, keepZoom: bool = False) -> None:
        self.pixmap = pixmap
        self.isPreview = isPreview
        if not keepZoom:
            self.zoom = None
            self.offset = QPointF(0, 0)
        self.update()

    def clear(self, message: str = "") -> None:
        self.pixmap = QPixmap()
        self.message = message
        self.update()

    def fitScale(self) -> float:
        """Fit inside the window. Full-res images never upscale past 100 %; thumbnails stretch to fill."""
        if self.pixmap.isNull():
            return 1.0
        fit = min(self.width() / self.pixmap.width(), self.height() / self.pixmap.height())
        return fit if self.isPreview else min(fit, 1.0)

    def resetZoom(self) -> None:
        self.zoom = None
        self.offset = QPointF(0, 0)
        self.update()

    def currentScale(self) -> float:
        return self.zoom if self.zoom is not None else self.fitScale()

    def toggleActualSize(self) -> None:
        self.zoom = None if self.zoom is not None else 1.0
        self.offset = QPointF(0, 0)
        self.update()

    def zoomBy(self, factor: float) -> None:
        self.zoom = max(ZOOM_MIN, min(ZOOM_MAX, self.currentScale() * factor))
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#08090c"))
        if self.pixmap.isNull():
            painter.setPen(QColor("#8a95a8"))
            painter.drawText(self.rect(), Qt.AlignCenter, self.message)
            return
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        scale = self.currentScale()
        width, height = self.pixmap.width() * scale, self.pixmap.height() * scale
        x = (self.width() - width) / 2 + self.offset.x()
        y = (self.height() - height) / 2 + self.offset.y()
        painter.drawPixmap(QRectF(x, y, width, height), self.pixmap, QRectF(self.pixmap.rect()))
        if self.isPreview and self.message:
            painter.setPen(QColor("#d7dce4"))
            painter.drawText(self.rect().adjusted(0, 0, -12, -10), Qt.AlignRight | Qt.AlignBottom, self.message)

    def wheelEvent(self, event) -> None:
        if not self.pixmap.isNull():
            self.zoomBy(ZOOM_STEP if event.angleDelta().y() > 0 else 1 / ZOOM_STEP)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.zoom is not None:
            self.dragStart = event.position() - self.offset
            self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, event) -> None:
        if self.dragStart is not None:
            self.offset = event.position() - self.dragStart
            self.update()

    def mouseReleaseEvent(self, _event) -> None:
        self.dragStart = None
        self.unsetCursor()

    def mouseDoubleClickEvent(self, _event) -> None:
        self.toggleActualSize()


class VideoPane(QWidget):
    """Lightweight player: play/pause, scrub, time, mute. Released completely when hidden."""

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.available = HAS_MULTIMEDIA
        self.scrubbing = False
        if not self.available:
            self.notice = QLabel("Video playback needs the PySide6 multimedia add-on. Use “Open in External App”.")
            self.notice.setAlignment(Qt.AlignCenter)
            self.notice.setObjectName("Muted")
            layout.addWidget(self.notice, 1)
            return
        self.videoWidget = QVideoWidget()
        self.videoWidget.setStyleSheet("background:#000;")
        layout.addWidget(self.videoWidget, 1)
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.videoWidget)
        controls = QHBoxLayout()
        controls.setContentsMargins(10, 0, 10, 6)
        self.playButton = QPushButton("▶ Play")
        self.playButton.setFixedWidth(100)
        self.playButton.clicked.connect(self.togglePlay)
        controls.addWidget(self.playButton)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.sliderPressed.connect(lambda: setattr(self, "scrubbing", True))
        self.slider.sliderReleased.connect(self.endScrub)
        self.slider.sliderMoved.connect(self.player.setPosition)
        controls.addWidget(self.slider, 1)
        self.timeLabel = QLabel("0:00 / 0:00")
        self.timeLabel.setObjectName("Muted")
        controls.addWidget(self.timeLabel)
        self.muteButton = QPushButton("Mute")
        self.muteButton.setCheckable(True)
        self.muteButton.toggled.connect(self.setMuted)
        controls.addWidget(self.muteButton)
        layout.addLayout(controls)
        self.player.durationChanged.connect(self.onDuration)
        self.player.positionChanged.connect(self.onPosition)
        self.player.playbackStateChanged.connect(self.onState)
        self.player.errorOccurred.connect(lambda _e, text: self.timeLabel.setText(f"Cannot play: {text[:60]}"))

    def setMuted(self, muted: bool) -> None:
        self.audio.setMuted(muted)
        self.muteButton.setText("Unmute" if muted else "Mute")

    def load(self, path: str, autoPlay: bool) -> None:
        if not self.available:
            return
        self.player.setSource(QUrl.fromLocalFile(path))
        self.slider.setValue(0)
        if autoPlay:
            self.player.play()

    def release(self) -> None:
        """Stop decoding and drop the file handle (called on every switch away from a video)."""
        if self.available:
            self.player.stop()
            self.player.setSource(QUrl())

    def togglePlay(self) -> None:
        if not self.available:
            return
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def seekBy(self, ms: int) -> None:
        if self.available:
            self.player.setPosition(max(0, min(self.player.duration(), self.player.position() + ms)))

    def endScrub(self) -> None:
        self.scrubbing = False
        self.player.setPosition(self.slider.value())

    def onDuration(self, duration: int) -> None:
        self.slider.setRange(0, max(0, duration))
        self.onPosition(self.player.position())

    def onPosition(self, position: int) -> None:
        if not self.scrubbing:
            self.slider.setValue(position)
        self.timeLabel.setText(f"{formatDuration(position / 1000)} / {formatDuration(self.player.duration() / 1000)}")

    def onState(self, state) -> None:
        self.playButton.setText("❚❚ Pause" if state == QMediaPlayer.PlayingState else "▶ Play")


class ViewerDialog(QDialog):
    """Non-modal lightbox. The main window owns the selection; the viewer mirrors its current file."""

    stepRequested = Signal(int)          # -1 previous, +1 next, -9999 first, +9999 last
    actionRequested = Signal(str)        # keep | delete | star | move | reset | explorer | external

    def __init__(self, broker: ThumbBroker, parent=None):
        super().__init__(parent)
        self.setWindowTitle("PhotoPulse Viewer")
        self.setObjectName("Lightbox")
        self.setWindowFlags(Qt.Window | Qt.WindowMinMaxButtonsHint | Qt.WindowCloseButtonHint)
        self.setModal(False)
        self.resize(1400, 900)
        self.broker = broker
        self.row: FileRow | None = None
        self.decoded: dict[int, QImage] = {}     # only prev / current / next ever live here
        self.keepIds: set[int] = set()
        self.pendingDecodes: set[int] = set()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(2)
        self.signals = DecodeSignals()
        self.signals.decoded.connect(self.onDecoded)
        screen = QGuiApplication.primaryScreen()
        longEdge = max(screen.size().width(), screen.size().height()) * screen.devicePixelRatio() if screen else 2560
        self.maxEdge = int(longEdge * DECODE_SCREEN_FACTOR)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.buildTopBar())
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        self.prevButton = self.navButton("‹", -1)
        self.nextButton = self.navButton("›", +1)
        self.stack = QStackedWidget()
        self.canvas = ImageCanvas()
        self.video = VideoPane()
        self.stack.addWidget(self.canvas)
        self.stack.addWidget(self.video)
        body.addWidget(self.prevButton)
        body.addWidget(self.stack, 1)
        body.addWidget(self.nextButton)
        layout.addLayout(body, 1)
        self.infoLabel = QLabel("")
        self.infoLabel.setObjectName("Muted")
        self.infoLabel.setContentsMargins(12, 4, 12, 6)
        layout.addWidget(self.infoLabel)
        self.buildShortcuts()

    # ------------------------------------------------------------------ build
    def buildTopBar(self) -> QWidget:
        bar = QWidget()
        bar.setObjectName("ViewerBar")
        row = QHBoxLayout(bar)
        row.setContentsMargins(12, 8, 12, 8)
        self.badge = QLabel("")
        self.badge.setFixedHeight(24)
        row.addWidget(self.badge)
        self.starLabel = QLabel("")
        self.starLabel.setStyleSheet("color:#f2c94c; font-size:14pt;")
        row.addWidget(self.starLabel)
        self.titleLabel = QLabel("")
        self.titleLabel.setObjectName("Headline")
        row.addWidget(self.titleLabel, 1)
        self.positionLabel = QLabel("")
        self.positionLabel.setObjectName("Muted")
        row.addWidget(self.positionLabel)
        self.autoAdvance = QCheckBox("Auto-advance")
        self.autoAdvance.setChecked(True)
        self.autoAdvance.setToolTip("After K / X / U, jump to the next file")
        row.addWidget(self.autoAdvance)
        self.triageButtons: dict[str, QPushButton] = {}
        for action, text, name in (("keep", "Keep K", "Primary"), ("delete", "Queue Del X", "Danger"),
                                   ("star", "Star S", ""), ("move", "Move M", ""), ("reset", "Reset U", "")):
            button = QPushButton(text)
            if name:
                button.setObjectName(name)
            button.clicked.connect(lambda _=False, a=action: self.actionRequested.emit(a))
            row.addWidget(button)
            self.triageButtons[action] = button
        externalButton = QPushButton("Open in External App")
        externalButton.clicked.connect(lambda: self.actionRequested.emit("external"))
        row.addWidget(externalButton)
        explorerButton = QPushButton("Explorer")
        explorerButton.setToolTip("Show in Explorer (E)")
        explorerButton.clicked.connect(lambda: self.actionRequested.emit("explorer"))
        row.addWidget(explorerButton)
        fullButton = QPushButton("Full screen F")
        fullButton.clicked.connect(self.toggleFullScreen)
        row.addWidget(fullButton)
        return bar

    def navButton(self, text: str, delta: int) -> QToolButton:
        button = QToolButton()
        button.setText(text)
        button.setObjectName("Flat")
        button.setFixedWidth(44)
        button.setStyleSheet("font-size:28pt; color:#8a95a8;")
        button.setAutoRepeat(True)
        button.clicked.connect(lambda: self.stepRequested.emit(delta))
        return button

    def buildShortcuts(self) -> None:
        bindings = {
            "Left": lambda: self.stepRequested.emit(-1), "Right": lambda: self.stepRequested.emit(+1),
            "Home": lambda: self.stepRequested.emit(-9999), "End": lambda: self.stepRequested.emit(+9999),
            "K": lambda: self.actionRequested.emit("keep"), "X": lambda: self.actionRequested.emit("delete"),
            "Delete": lambda: self.actionRequested.emit("delete"), "S": lambda: self.actionRequested.emit("star"),
            "M": lambda: self.actionRequested.emit("move"), "U": lambda: self.actionRequested.emit("reset"),
            "E": lambda: self.actionRequested.emit("explorer"), "Ctrl+Return": lambda: self.actionRequested.emit("external"),
            "F": self.toggleFullScreen, "F11": self.toggleFullScreen, "Z": self.canvas.toggleActualSize,
            "Space": self.video.togglePlay, "Shift+Right": lambda: self.video.seekBy(5000),
            "Shift+Left": lambda: self.video.seekBy(-5000),
            "+": lambda: self.canvas.zoomBy(ZOOM_STEP), "-": lambda: self.canvas.zoomBy(1 / ZOOM_STEP),
            "0": self.canvas.resetZoom,
        }
        for key, fn in bindings.items():
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.WindowShortcut)
            shortcut.activated.connect(fn)

    # ------------------------------------------------------------------ show
    def showRow(self, row: FileRow | None, position: int, total: int,
                prevRow: FileRow | None = None, nextRow: FileRow | None = None) -> None:
        """Display *row*; keep decoded images only for prev / current / next."""
        switching = self.row is None or row is None or row.id != self.row.id
        previousKind = self.row.kind if self.row else None
        self.row = row
        if row is None:
            self.video.release()
            self.decoded.clear()
            self.canvas.clear("Nothing to show in this view")
            self.titleLabel.setText("")
            self.positionLabel.setText("0 / 0")
            self.badge.setText("")
            return
        self.updateHeader(row, position, total)
        self.prevButton.setEnabled(position > 1)
        self.nextButton.setEnabled(position < total)
        if not switching:
            return
        self.keepIds = {r.id for r in (prevRow, row, nextRow) if r is not None}
        for fileId in [i for i in self.decoded if i not in self.keepIds]:
            del self.decoded[fileId]  # release full-res pixmaps we walked away from
        if previousKind == KIND_VIDEO:
            self.video.release()
        if row.kind == KIND_VIDEO and self.video.available:
            self.stack.setCurrentWidget(self.video)
            self.video.load(row.path, autoPlay=True)
        else:
            self.stack.setCurrentWidget(self.canvas)
            self.showImage(row)
        for neighbor in (nextRow, prevRow):
            if neighbor is not None and neighbor.kind == KIND_PHOTO:
                self.requestDecode(neighbor)

    def updateHeader(self, row: FileRow, position: int, total: int) -> None:
        text, color = STATUS_BADGES.get(row.status, ("", "#3a4557")) if row.isMedia else ("OTHER", "#3a4557")
        self.badge.setText(f"  {text}  ")
        self.badge.setStyleSheet(f"background:{color}; color:#ffffff; border-radius:5px; font-weight:700; padding:2px 6px;")
        self.starLabel.setText("★" if row.starred else "")
        self.titleLabel.setText(row.name)
        self.positionLabel.setText(f"{position:,} / {total:,}")
        self.setWindowTitle(f"{row.name} — PhotoPulse Viewer")
        dims = f"{row.width} × {row.height}   ·   " if row.width and row.height else ""
        duration = self.broker.durations.get(row.id)
        extra = f"{formatDuration(duration)}   ·   " if duration else ""
        self.infoLabel.setText(f"{dims}{extra}{Actions.formatBytes(row.size)} ({row.size:,} B)   ·   "
                               f"{Actions.formatTime(row.mtime)}   ·   {row.dirPath}")
        for action in ("keep", "delete", "star", "reset"):
            self.triageButtons[action].setEnabled(row.isMedia)

    def showImage(self, row: FileRow) -> None:
        full = self.decoded.get(row.id)
        if full is not None and not full.isNull():
            self.canvas.message = ""
            self.canvas.setImage(QPixmap.fromImage(full), isPreview=False)
            return
        thumb = self.broker.pixmapFor(row)
        if thumb is not None and not thumb.isNull():
            self.canvas.message = "Loading full resolution…" if row.kind == KIND_PHOTO else ""
            self.canvas.setImage(thumb, isPreview=True)
        else:
            self.canvas.clear("Loading…" if row.kind == KIND_PHOTO else row.ext.lstrip(".").upper())
        if row.kind == KIND_PHOTO:
            self.requestDecode(row)
        elif row.kind == KIND_VIDEO:
            self.canvas.message = "Video playback unavailable — use Open in External App"

    def requestDecode(self, row: FileRow) -> None:
        if row.id in self.decoded or row.id in self.pendingDecodes:
            return
        self.pendingDecodes.add(row.id)
        self.pool.start(DecodeJob(row.id, row.path, self.maxEdge, self.signals))

    def onDecoded(self, fileId: int, image: QImage) -> None:
        self.pendingDecodes.discard(fileId)
        current = self.row.id if self.row else None
        if fileId not in self.keepIds:
            return  # user already moved on; never hold more than prev/current/next
        self.decoded[fileId] = image
        if fileId == current:
            if image.isNull():
                self.canvas.message = "Could not decode full resolution (showing thumbnail)"
                self.canvas.update()
            else:
                self.canvas.message = ""
                self.canvas.setImage(QPixmap.fromImage(image), isPreview=False)

    def decodedIds(self) -> set[int]:
        return set(self.decoded)

    # ----------------------------------------------------------------- window
    def toggleFullScreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape and self.isFullScreen():
            self.showNormal()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event) -> None:
        self.releaseAll()
        super().closeEvent(event)

    def done(self, result: int) -> None:
        self.releaseAll()
        super().done(result)

    def releaseAll(self) -> None:
        self.video.release()
        self.decoded.clear()
        self.keepIds.clear()
        self.row = None
        QTimer.singleShot(0, self.canvas.clear)
