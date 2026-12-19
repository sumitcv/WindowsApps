"""Lightbox viewer: navigation model, triage from the viewer, memory bounds, HEIC decode."""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

import Scanner  # noqa: E402
import Thumbnails  # noqa: E402
from DB import STATUS_DELETE, STATUS_KEEP, PhotoDB  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture()
def window(app, tmp_path: Path, monkeypatch):
    from PIL import Image

    from UI import GridView, MainWindow

    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData"))
    monkeypatch.setattr(GridView.ThumbBroker, "makeExecutor", lambda self: ThreadPoolExecutor(max_workers=2))
    monkeypatch.setattr(MainWindow.MainWindow, "closeEvent", lambda self, e: e.accept())
    root = tmp_path / "Photos"
    root.mkdir()
    for i in range(8):
        Image.new("RGB", (1200 + i, 800), (i * 30, 90, 140)).save(root / f"p{i:02}.jpg")
    db = PhotoDB(tmp_path / "viewer.db")
    folderId = db.addWatchedFolder(str(root))
    Scanner.scanFolder(db, db.watchedFolder(folderId))
    win = MainWindow.MainWindow(db)
    win.show()
    app.processEvents()
    yield win, db, folderId
    if win.viewer is not None:
        win.viewer.close()
    win.broker.shutdown()
    win.pool.waitForDone(3000)
    win.deleteLater()
    app.processEvents()
    db.close()


def waitFor(app, condition, seconds: float = 5.0) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def testNeighborAndStepHelpers(window):
    win, db, folderId = window
    model = win.model
    first, second, third = model.ids[:3]
    assert model.neighborIds(first) == (None, second)
    assert model.neighborIds(second) == (first, third)
    assert model.stepFrom(first, -1) == first          # clamps at the start
    assert model.stepFrom(first, +9999) == model.ids[-1]
    model.removeIds([second])                           # e.g. X in All removes the file under the cursor
    assert model.stepFrom(second, +1, fallbackRow=1) == third
    assert model.stepFrom(second, -1, fallbackRow=1) == first


def testViewerOpensAndNavigates(window, app):
    win, db, folderId = window
    win.setCurrentRow(0)
    win.runAction("open")
    viewer = win.viewer
    assert viewer is not None and viewer.isVisible()
    assert viewer.positionLabel.text() == "1 / 8"
    viewer.stepRequested.emit(+1)
    assert win.selection.currentIndex().row() == 1
    assert viewer.titleLabel.text() == "p01.jpg"
    viewer.stepRequested.emit(+9999)
    assert viewer.positionLabel.text() == "8 / 8"
    assert not viewer.nextButton.isEnabled()
    assert waitFor(app, lambda: not viewer.canvas.isPreview and not viewer.canvas.pixmap.isNull())
    assert viewer.canvas.pixmap.width() == 1207  # full resolution, not the 320 px thumbnail


def testViewerTriageAndAutoAdvance(window, app):
    win, db, folderId = window
    win.setCurrentRow(0)
    win.openViewer()
    viewer = win.viewer
    firstId = win.currentFileId()
    viewer.autoAdvance.setChecked(False)
    viewer.actionRequested.emit("keep")
    assert db.getRow(firstId).status == STATUS_KEEP
    assert win.currentFileId() == firstId               # auto-advance off: stays put
    assert "KEEP" in viewer.badge.text()
    viewer.actionRequested.emit("star")
    assert viewer.starLabel.text() == "★"
    viewer.autoAdvance.setChecked(True)
    viewer.actionRequested.emit("delete")               # leaves the All tab, next file slides in
    assert db.getRow(firstId).status == STATUS_DELETE
    assert win.model.rowForId(firstId) is None
    assert viewer.positionLabel.text() == "1 / 7"


def testViewerHoldsAtMostThreeDecodedImages(window, app):
    win, db, folderId = window
    win.setCurrentRow(0)
    win.openViewer()
    viewer = win.viewer
    for _ in range(6):
        viewer.stepRequested.emit(+1)
        waitFor(app, lambda: not viewer.pendingDecodes, 3)
        assert len(viewer.decodedIds()) <= 3
        assert viewer.decodedIds() <= viewer.keepIds
    viewer.close()
    assert viewer.decodedIds() == set()


def testHeicDecodeAndThumb(tmp_path):
    pillowHeif = pytest.importorskip("pillow_heif")
    from PIL import Image

    from UI.ViewerDialog import decodeImage

    pillowHeif.register_heif_opener()
    src = tmp_path / "shot.heic"
    Image.new("RGB", (900, 600), (10, 200, 90)).save(src, format="HEIF")
    image = decodeImage(str(src), 4000)
    assert not image.isNull() and (image.width(), image.height()) == (900, 600)
    st = src.stat()
    thumbPath, width, height = Thumbnails.generateThumb(str(src), "photo", st.st_size, st.st_mtime,
                                                        str(tmp_path / "thumbs"))
    assert thumbPath and (width, height) == (900, 600)
