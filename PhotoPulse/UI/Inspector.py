"""Right-hand inspector: large preview, exact metadata and triage buttons."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QRunnable, QSize, Qt, QThreadPool, Signal
from PySide6.QtGui import QImage, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QFormLayout, QFrame, QGridLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from Actions import formatBytes, formatExactBytes, formatTime
from DB import KIND_PHOTO, FileRow
from UI.GridView import ThumbBroker
from UI.ReviewTable import STATUS_LABELS

PREVIEW_EDGE = 1400


class PreviewSignals(QObject):
    loaded = Signal(int, QImage)


class PreviewLoader(QRunnable):
    """Decode a downscaled preview off the UI thread (QImageReader scales during decode)."""

    def __init__(self, fileId: int, path: str, signals: PreviewSignals):
        super().__init__()
        self.fileId, self.path, self.signals = fileId, path, signals
        self.setAutoDelete(True)

    def run(self) -> None:
        reader = QImageReader(self.path)
        reader.setAutoTransform(True)
        size = reader.size()
        if size.isValid() and max(size.width(), size.height()) > PREVIEW_EDGE:
            reader.setScaledSize(size.scaled(QSize(PREVIEW_EDGE, PREVIEW_EDGE), Qt.KeepAspectRatio))
        image = reader.read()
        self.signals.loaded.emit(self.fileId, image)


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
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(2)
        self.signals = PreviewSignals()
        self.signals.loaded.connect(self.onPreviewLoaded)
        broker.thumbReady.connect(self.onThumbReady)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)
        self.preview = QLabel("No selection")
        self.preview.setObjectName("Preview")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setMinimumSize(260, 220)
        self.preview.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.preview.setToolTip("Double-click to open in the viewer")
        self.preview.installEventFilter(self)  # pixmap must not drive panel width
        layout.addWidget(self.preview, 3)

        self.title = QLabel("")
        self.title.setObjectName("Headline")
        self.title.setWordWrap(True)
        self.title.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.title)

        card = QFrame()
        card.setObjectName("Card")
        form = QFormLayout(card)
        form.setContentsMargins(10, 8, 10, 8)
        form.setLabelAlignment(Qt.AlignRight)
        self.fields: dict[str, QLabel] = {}
        for key, label in (("status", "Status"), ("size", "Size"), ("exact", "Exact"), ("dims", "Dimensions"),
                           ("mtime", "Modified"), ("kind", "Kind"), ("folder", "Folder"), ("sha", "SHA-256"),
                           ("dup", "Duplicate")):
            value = QLabel("")
            value.setObjectName("Metric" if key in ("status", "exact") else "")
            value.setWordWrap(True)
            value.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            self.fields[key] = value
            muted = QLabel(label)
            muted.setObjectName("Muted")
            form.addRow(muted, value)
        layout.addWidget(card)

        grid = QGridLayout()
        grid.setSpacing(6)
        self.buttons: dict[str, QPushButton] = {}
        specs = [("keep", "Keep  K", 0, 0), ("delete", "Queue Del  X", 0, 1), ("star", "Star  S", 1, 0),
                 ("move", "Move  M", 1, 1), ("reset", "Reset  U", 2, 0), ("explorer", "Show in Explorer", 2, 1)]
        for action, text, r, c in specs:
            button = QPushButton(text)
            if action == "delete":
                button.setObjectName("Danger")
            elif action == "keep":
                button.setObjectName("Primary")
            button.clicked.connect(lambda _=False, a=action: self.actionRequested.emit(a))
            grid.addWidget(button, r, c)
            self.buttons[action] = button
        layout.addLayout(grid)
        layout.addStretch(1)
        self.showRow(None, 0)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.preview and event.type() == QEvent.MouseButtonDblClick and self.current is not None:
            self.actionRequested.emit("open")
            return True
        return super().eventFilter(watched, event)

    def showRow(self, row: FileRow | None, selectedCount: int) -> None:
        self.current = row
        self.currentImage = None
        enabled = row is not None
        for action, button in self.buttons.items():
            triage = action in ("keep", "delete", "star", "reset")
            button.setEnabled(enabled and (not triage or row.isMedia))
        if row is None:
            self.preview.setPixmap(QPixmap())
            self.preview.setText("No selection")
            self.title.setText("")
            for value in self.fields.values():
                value.setText("")
            return
        suffix = f"   (+{selectedCount - 1} more selected)" if selectedCount > 1 else ""
        self.title.setText(row.name + suffix)
        self.fields["status"].setText(STATUS_LABELS.get(row.status, row.status) if row.isMedia else "Other (not triaged)")
        self.fields["size"].setText(formatBytes(row.size))
        self.fields["exact"].setText(formatExactBytes(row.size))
        self.fields["dims"].setText(f"{row.width} × {row.height}" if row.width and row.height else "—")
        self.fields["mtime"].setText(formatTime(row.mtime))
        self.fields["kind"].setText(f"{row.kind.capitalize()} · {row.ext.lstrip('.').upper()}" + ("  ★" if row.starred else ""))
        self.fields["folder"].setText(row.dirPath)
        self.fields["sha"].setText(row.sha256 or "not hashed")
        self.fields["dup"].setText(f"group {row.dupGroup}" if row.dupGroup else "—")
        self.preview.setText("")
        pix = self.broker.pixmapFor(row)
        self.setPreviewPixmap(pix)
        if pix is None and not row.isMedia:
            self.preview.setText(row.ext.lstrip(".").upper() or "FILE")
        if row.kind == KIND_PHOTO:
            self.pool.start(PreviewLoader(row.id, row.path, self.signals))

    def setPreviewPixmap(self, pix: QPixmap | None) -> None:
        if pix is None or pix.isNull():
            self.preview.setPixmap(QPixmap())
            return
        self.preview.setPixmap(pix.scaled(self.preview.size() - QSize(8, 8), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def onThumbReady(self, fileId: int) -> None:
        if self.current is not None and self.current.id == fileId and self.currentImage is None:
            self.setPreviewPixmap(self.broker.pixmapFor(self.current, request=False))

    def onPreviewLoaded(self, fileId: int, image: QImage) -> None:
        if self.current is None or self.current.id != fileId or image.isNull():
            return
        self.currentImage = image
        self.setPreviewPixmap(QPixmap.fromImage(image))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.currentImage is not None:
            self.setPreviewPixmap(QPixmap.fromImage(self.currentImage))
        elif self.current is not None:
            self.setPreviewPixmap(self.broker.pixmapFor(self.current, request=False))
