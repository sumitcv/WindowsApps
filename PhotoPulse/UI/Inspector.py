"""Right-hand inspector: preview, optional histogram, exact metadata rows and triage actions.

Rows (in order): Date Taken, Date Modified, Type, Size, Dimensions / Duration, Path, Status.
Everything that needs file I/O (downscaled preview, histogram, EXIF / mvhd
capture date, video duration) runs off the UI thread for the selected file only.
"""
from __future__ import annotations

from collections import Counter

from PySide6.QtCore import QEvent, QObject, QPointF, QRunnable, QSize, Qt, QThreadPool, Signal
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from Actions import formatBytes, formatTime
from DB import KIND_PHOTO, KIND_VIDEO, FileRow
from Scanner import formatDuration, readDateTaken, readVideoDuration, typeLabel
from UI import Theme
from UI.GridView import ThumbBroker
from UI.ReviewTable import STATUS_LABELS

PREVIEW_EDGE = 1400
HISTOGRAM_EDGE = 160  # pixels on the long edge used for the histogram (about 15k samples: instant)
FIELD_ROWS = [("taken", "Date Taken"), ("modified", "Date Modified"), ("type", "Type"), ("size", "Size"),
              ("dims", "Dimensions"), ("path", "Path"), ("status", "Status")]
CHANNEL_COLORS = (("#EF4444", 2), ("#22C55E", 1), ("#3B82F6", 0))  # (colour, byte offset in BGRA)


def computeHistogram(image: QImage) -> list[list[int]] | None:
    """256-bin R, G, B histograms of a small copy of *image*."""
    if image.isNull():
        return None
    small = image.scaled(HISTOGRAM_EDGE, HISTOGRAM_EDGE, Qt.KeepAspectRatio, Qt.FastTransformation) \
        .convertToFormat(QImage.Format_RGB32)
    data = bytes(small.constBits())[:small.width() * small.height() * 4]
    channels = []
    for _color, offset in CHANNEL_COLORS:
        counts = Counter(data[offset::4])
        channels.append([counts.get(value, 0) for value in range(256)])
    return channels


class PreviewSignals(QObject):
    loaded = Signal(int, QImage, object, object, object)  # fileId, image, histogram, dateTaken, duration


class PreviewLoader(QRunnable):
    """Selected-file work off the UI thread: downscaled decode, histogram, capture date, video duration."""

    def __init__(self, row: FileRow, wantHistogram: bool, needDuration: bool, signals: PreviewSignals):
        super().__init__()
        self.row, self.wantHistogram, self.needDuration, self.signals = row, wantHistogram, needDuration, signals
        self.setAutoDelete(True)

    def run(self) -> None:
        image = QImage()
        if self.row.kind == KIND_PHOTO:
            reader = QImageReader(self.row.path)
            reader.setAutoTransform(True)
            size = reader.size()
            if size.isValid() and max(size.width(), size.height()) > PREVIEW_EDGE:
                reader.setScaledSize(size.scaled(QSize(PREVIEW_EDGE, PREVIEW_EDGE), Qt.KeepAspectRatio))
            image = reader.read()
        histogram = computeHistogram(image) if self.wantHistogram and not image.isNull() else None
        dateTaken = readDateTaken(self.row.path, self.row.kind)
        duration = readVideoDuration(self.row.path) if self.needDuration else None
        self.signals.loaded.emit(self.row.id, image, histogram, dateTaken, duration)


class HistogramWidget(QFrame):
    """Overlaid R / G / B luminance curves (painted with the active theme's frame)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Histogram")
        self.setFixedHeight(92)
        self.channels: list[list[int]] | None = None

    def setChannels(self, channels: list[list[int]] | None) -> None:
        self.channels = channels
        self.update()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        area = self.rect().adjusted(8, 8, -8, -8)
        if not self.channels:
            painter.setPen(Theme.color("textFaint"))
            painter.drawText(area, Qt.AlignCenter, "Histogram")
            return
        peak = max(1, max(max(channel[1:255]) for channel in self.channels))  # ignore clipped 0 / 255 spikes
        for (color, _offset), channel in zip(CHANNEL_COLORS, self.channels):
            path = QPainterPath(QPointF(area.left(), area.bottom()))
            for value in range(256):
                x = area.left() + area.width() * value / 255
                y = area.bottom() - area.height() * min(1.0, channel[value] / peak)
                path.lineTo(QPointF(x, y))
            path.lineTo(QPointF(area.right(), area.bottom()))
            path.closeSubpath()
            line, fill = QColor(color), QColor(color)
            fill.setAlpha(70)
            painter.fillPath(path, fill)
            painter.setPen(QPen(line, 1.2))
            painter.drawPath(path)


class Inspector(QWidget):
    actionRequested = Signal(str)  # keep | delete | star | move | reset | explorer | open

    def __init__(self, broker: ThumbBroker, parent=None):
        super().__init__(parent)
        self.setObjectName("InspectorPanel")
        self.setMinimumWidth(300)
        self.setMaximumWidth(720)
        self.broker = broker
        self.current: FileRow | None = None
        self.currentImage: QImage | None = None
        self.histogramEnabled = True
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(2)
        self.signals = PreviewSignals()
        self.signals.loaded.connect(self.onPreviewLoaded)
        broker.thumbReady.connect(self.onThumbReady)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setObjectName("InspectorScroll")
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        outer.addWidget(scroll)
        body = QWidget()
        body.setObjectName("InspectorBody")
        scroll.setWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(16, 16, 16, 12)
        layout.setSpacing(12)

        self.preview = QLabel("No selection")
        self.preview.setObjectName("Preview")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setMinimumSize(240, 200)
        self.preview.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.preview.setToolTip("Double-click to open in the viewer")
        self.preview.installEventFilter(self)  # pixmap must not drive panel width
        layout.addWidget(self.preview, 3)

        self.histogram = HistogramWidget()
        layout.addWidget(self.histogram)

        chipRow = QHBoxLayout()
        chipRow.setSpacing(6)
        self.formatChip = QLabel("")
        self.formatChip.setObjectName("InfoChip")
        self.shapeChip = QLabel("")
        self.shapeChip.setObjectName("InfoChip")
        chipRow.addWidget(self.formatChip)
        chipRow.addWidget(self.shapeChip)
        chipRow.addStretch(1)
        layout.addLayout(chipRow)
        self.selectionNote = QLabel("")
        self.selectionNote.setObjectName("Muted")
        self.selectionNote.setVisible(False)
        layout.addWidget(self.selectionNote)

        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(9)
        grid.setColumnStretch(1, 1)
        self.fields: dict[str, QLabel] = {}
        self.fieldNames: dict[str, QLabel] = {}
        for rowIndex, (key, label) in enumerate(FIELD_ROWS):
            name = QLabel(label)
            name.setObjectName("FieldName")
            name.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            value = QLabel("")
            value.setObjectName("FieldValue")
            value.setWordWrap(True)
            value.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            grid.addWidget(name, rowIndex, 0)
            grid.addWidget(value, rowIndex, 1)
            self.fields[key] = value
            self.fieldNames[key] = name
        layout.addLayout(grid)
        layout.addStretch(1)

        divider = QFrame()
        divider.setObjectName("Divider")
        layout.addWidget(divider)
        self.buttons: dict[str, QPushButton] = {}

        def makeButton(action: str, text: str, objectName: str = "") -> QPushButton:
            button = QPushButton(text)
            if objectName:
                button.setObjectName(objectName)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(lambda _=False, a=action: self.actionRequested.emit(a))
            self.buttons[action] = button
            return button

        layout.addWidget(makeButton("keep", "✓  Keep (K)", "Keep"))
        pair = QHBoxLayout()
        pair.setSpacing(8)
        pair.addWidget(makeButton("star", "☆  Star (S)"))
        pair.addWidget(makeButton("move", "⇄  Move (M)"))
        layout.addLayout(pair)
        layout.addWidget(makeButton("delete", "✕  Queue Delete (X)", "DangerOutline"))
        layout.addWidget(makeButton("explorer", "Open in Explorer", "Link"), 0, Qt.AlignHCenter)
        self.showRow(None, 0)

    # ---------------------------------------------------------------- state
    def setHistogramEnabled(self, enabled: bool) -> None:
        self.histogramEnabled = enabled
        self.histogram.setVisible(enabled)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.preview and event.type() == QEvent.MouseButtonDblClick and self.current is not None:
            self.actionRequested.emit("open")
            return True
        return super().eventFilter(watched, event)

    def showRow(self, row: FileRow | None, selectedCount: int, duration: float | None = None) -> None:
        self.current = row
        self.currentImage = None
        self.histogram.setChannels(None)
        enabled = row is not None
        for action, button in self.buttons.items():
            triage = action in ("keep", "delete", "star")
            button.setEnabled(enabled and (not triage or row.isMedia))
        if row is None:
            self.preview.setPixmap(QPixmap())
            self.preview.setText("No selection")
            self.formatChip.setVisible(False)
            self.shapeChip.setVisible(False)
            self.selectionNote.setVisible(False)
            for value in self.fields.values():
                value.setText("")
            return
        self.buttons["star"].setText("★  Starred (S)" if row.starred else "☆  Star (S)")
        self.selectionNote.setText(f"+{selectedCount - 1:,} more selected — actions apply to all")
        self.selectionNote.setVisible(selectedCount > 1)
        ext = row.ext.lstrip(".").upper() or "FILE"
        self.formatChip.setText(f"{'JPEG' if ext in ('JPG', 'JPE') else ext} · {formatBytes(row.size)}")
        self.formatChip.setVisible(True)
        self.fields["taken"].setText("…" if row.isMedia else "—")
        self.fields["modified"].setText(formatTime(row.mtime))
        self.fields["type"].setText(typeLabel(row.path, row.kind))
        self.fields["size"].setText(f"{formatBytes(row.size)} ({row.size:,} B)")
        self.setPathText(row.path)
        status = STATUS_LABELS.get(row.status, row.status) if row.isMedia else "Other (not triaged)"
        self.fields["status"].setText(("Unreviewed" if row.status == "unreviewed" and row.isMedia else status)
                                      + ("  ★" if row.starred else ""))
        self.showShape(row, duration)
        self.preview.setText("")
        pix = self.broker.pixmapFor(row)
        self.setPreviewPixmap(pix)
        if pix is None and not row.isMedia:
            self.preview.setText(ext)
        if row.kind == KIND_VIDEO and pix is not None and self.histogramEnabled:
            self.histogram.setChannels(computeHistogram(pix.toImage()))
        if row.isMedia:
            self.pool.start(PreviewLoader(row, self.histogramEnabled, row.kind == KIND_VIDEO and duration is None,
                                          self.signals))

    def setPathText(self, path: str) -> None:
        """Full path: middle-elided to the panel width (paths have no spaces to wrap at); full text in the tooltip."""
        label = self.fields["path"]
        label.setToolTip(path)
        width = max(80, label.width() - 4)
        label.setText(label.fontMetrics().elidedText(path, Qt.ElideMiddle, width))

    def showShape(self, row: FileRow, duration: float | None) -> None:
        """Dimensions for photos, duration for videos (both in the chip and the details row)."""
        if row.kind == KIND_VIDEO:
            self.fieldNames["dims"].setText("Duration")
            text = formatDuration(duration) if duration else "—"
            self.fields["dims"].setText(text if not duration else f"{text}  ({duration:,.1f} s)")
            self.shapeChip.setText(f"▶ {text}")
            self.shapeChip.setVisible(bool(duration))
        else:
            self.fieldNames["dims"].setText("Dimensions")
            dims = f"{row.width} × {row.height}" if row.width and row.height else "—"
            self.fields["dims"].setText(dims)
            self.shapeChip.setText(f"{row.width}×{row.height}")
            self.shapeChip.setVisible(bool(row.width and row.height))

    def setPreviewPixmap(self, pix: QPixmap | None) -> None:
        if pix is None or pix.isNull():
            self.preview.setPixmap(QPixmap())
            return
        self.preview.setPixmap(pix.scaled(self.preview.size() - QSize(8, 8), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def onThumbReady(self, fileId: int) -> None:
        if self.current is not None and self.current.id == fileId and self.currentImage is None:
            pix = self.broker.pixmapFor(self.current, request=False)
            self.setPreviewPixmap(pix)
            if self.current.kind == KIND_VIDEO and pix is not None and self.histogramEnabled:
                self.histogram.setChannels(computeHistogram(pix.toImage()))

    def onPreviewLoaded(self, fileId: int, image: QImage, histogram, dateTaken, duration) -> None:
        row = self.current
        if row is None or row.id != fileId:
            return
        self.fields["taken"].setText(formatTime(dateTaken) if dateTaken else "—")
        if duration:
            self.broker.durations.setdefault(fileId, duration)
            self.showShape(row, duration)
        if histogram is not None:
            self.histogram.setChannels(histogram)
        if image.isNull():
            return
        self.currentImage = image
        self.setPreviewPixmap(QPixmap.fromImage(image))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.current is not None:
            self.setPathText(self.current.path)
        if self.currentImage is not None:
            self.setPreviewPixmap(QPixmap.fromImage(self.currentImage))
        elif self.current is not None:
            self.setPreviewPixmap(self.broker.pixmapFor(self.current, request=False))
