"""Offscreen smoke tests for the Qt layer (model virtualization, views, triage keys, purge dialog)."""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

import Scanner  # noqa: E402
from DB import STATUS_DELETE, STATUS_KEEP, PhotoDB  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture()
def window(app, tmp_path: Path, monkeypatch):
    from PIL import Image

    from UI import GridView, MainWindow

    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData"))
    monkeypatch.setattr(GridView.ThumbBroker, "makeExecutor",
                        lambda self: ThreadPoolExecutor(max_workers=2))
    monkeypatch.setattr(MainWindow.MainWindow, "closeEvent", lambda self, e: e.accept())
    root = tmp_path / "Photos"
    (root / "Trip").mkdir(parents=True)
    for i in range(12):
        Image.new("RGB", (64 + i, 48), (i * 20, 80, 120)).save(root / ("Trip" if i % 2 else "") / f"p{i:02}.jpg")
    (root / "notes.pdf").write_bytes(b"%PDF-1.4")
    db = PhotoDB(tmp_path / "ui.db")
    folderId = db.addWatchedFolder(str(root))
    Scanner.scanFolder(db, db.watchedFolder(folderId))
    win = MainWindow.MainWindow(db)
    win.show()
    app.processEvents()
    yield win, db, folderId, root
    win.broker.shutdown()
    win.pool.waitForDone(3000)
    win.deleteLater()
    app.processEvents()
    db.close()


def testInitialListAndCounts(window):
    win, db, folderId, root = window
    assert win.model.rowCount() == 12
    assert "12 Media" in win.scopeCountsLabel.text()
    assert "1 Other" in win.scopeCountsLabel.text()
    assert "13 Total" in win.scopeCountsLabel.text()


def testScopeAndBreadcrumb(window, app):
    win, db, folderId, root = window
    win.sidebar.selectScope(folderId, str(root / "Trip"))
    app.processEvents()
    assert win.model.rowCount() == 6
    crumbTexts = [win.crumbBox.itemAt(i).widget().text() for i in range(win.crumbBox.count())
                  if isinstance(win.crumbBox.itemAt(i).widget(), QtWidgets.QToolButton)]
    assert crumbTexts[-1] == "Trip"


def testTriageKeysAndTabs(window, app):
    win, db, folderId, root = window
    win.setCurrentRow(0)
    first = win.currentFileId()
    win.runAction("delete")
    assert db.getRow(first).status == STATUS_DELETE
    assert win.currentFileId() != first  # auto-advance
    win.runAction("keep")
    win.runAction("star")
    assert db.folderCounts(folderId).queuedDelete == 1
    win.tabBar.setCurrentIndex(3)
    assert win.model.rowCount() == 1
    win.tabBar.setCurrentIndex(6)
    assert win.model.rowCount() == 1
    win.runAction("delete")  # ignored for non-media
    assert db.folderCounts(folderId).queuedDelete == 1
    assert len(db.queryFileIds(folderId, None, STATUS_KEEP)) == 1


def testViewModesShareSelection(window, app):
    win, db, folderId, root = window
    win.setCurrentRow(3)
    target = win.currentFileId()
    for mode in ("list", "compact", "grid", "details"):
        win.setViewMode(mode)
        app.processEvents()
        assert win.currentFileId() == target
    win.setViewMode("grid")
    win.grid.setTileSize(250)
    for _ in range(50):
        app.processEvents()
        if len(win.broker.cache):
            break
        win.pool.waitForDone(20)
        import time
        time.sleep(0.02)
    assert win.grid.gridDelegate.tile == 250


def testPurgeDialogTwoSteps(app, tmp_path):
    from UI.PurgeDialog import PurgeDialog
    from DB import FileRow

    rows = [FileRow(i, 1, f"C:\\x\\f{i}.jpg", "C:\\x", f"f{i}.jpg", ".jpg", "photo", 100 * i, 0, None, None,
                    STATUS_DELETE, 0, None, None) for i in range(1, 4)]
    dialog = PurgeDialog(rows, "test scope")
    assert not dialog.purgeButton.isVisible() or not dialog.purgeButton.isEnabled()
    dialog.goTo(1)
    assert not dialog.purgeButton.isEnabled()
    dialog.ackBox.setChecked(True)
    dialog.countEdit.setText("2")
    assert not dialog.purgeButton.isEnabled()
    dialog.countEdit.setText("3")
    assert dialog.purgeButton.isEnabled()
    dialog.deleteLater()


def testDeleteKeyHidesFromAllTab(window, app):
    win, db, folderId, root = window
    win.setCurrentRow(2)
    third, fourth = win.model.fileId(2), win.model.fileId(3)
    win.runAction("delete")
    assert win.model.rowCount() == 11
    assert win.model.rowForId(third) is None
    assert win.currentFileId() == fourth  # next photo slides into place
    win.tabBar.setCurrentIndex(3)
    win.runAction("reset")  # U in the Delete tab brings it back
    assert win.model.rowCount() == 0
    win.tabBar.setCurrentIndex(0)
    assert win.model.rowCount() == 12


def testDragOutCarriesFileUrls(window):
    win, db, folderId, root = window
    indexes = [win.model.index(0, 0), win.model.index(1, 0), win.model.index(1, 3)]
    mime = win.model.mimeData(indexes)
    paths = [u.toLocalFile() for u in mime.urls()]
    assert len(paths) == 2 and all(os.path.isfile(p) for p in paths)
    assert win.details.dragEnabled() and win.grid.dragEnabled()


def testAddAndRemoveSeveralFolders(window, app, tmp_path):
    win, db, folderId, root = window
    extra = [tmp_path / "DriveE", tmp_path / "DriveF"]
    for folder in extra:
        folder.mkdir()
    assert win.sidebar.addFolders([str(p) for p in extra] + [str(root)]) == 2  # duplicate skipped
    app.processEvents()
    win.pool.waitForDone(5000)
    app.processEvents()
    ids = [f.id for f in db.watchedFolders() if f.path != str(root)]
    assert len(ids) == 2
    win.sidebar.removeFolders(ids)
    assert [f.path for f in db.watchedFolders()] == [str(root)]


def testBreakdownStrip(window):
    win, db, folderId, root = window
    text = win.breakdownLabel.text()
    assert "Files 13" in text and "Images" in text and "PDF" in text
    from UI.MainWindow import BreakdownDialog
    dialog = BreakdownDialog("scope", db.extensionBreakdown(None, None))
    dialog.deleteLater()


def testChipCountsFollowTriage(window, app):
    win, db, folderId, root = window
    assert win.tabBar.tabText(0) == "All (12)" and win.tabBar.tabText(6) == "Other (1)"
    win.setCurrentRow(0)
    win.runAction("delete")
    win.runAction("keep")
    win.runAction("star")
    assert win.tabBar.tabText(0) == "All (11)"
    assert win.tabBar.tabText(1) == "Unreviewed (10)"
    assert win.tabBar.tabText(2) == "Keep (1)"
    assert win.tabBar.tabText(3) == "Queue Delete (1)"
    assert win.tabBar.tabText(5) == "Starred (1)"
    assert not win.tabBar.chips[4].isVisibleTo(win)  # Dupes chip only appears once duplicates exist
    assert "Purge Queue (1)" in win.purgeButton.text()


def testThemeToggleRepaintsAndPersists(window, app, tmp_path):
    from PySide6.QtCore import QSettings

    from UI import Theme
    win, db, folderId, root = window
    win.settings = QSettings(str(tmp_path / "settings.ini"), QSettings.IniFormat)  # never touch the real profile
    win.setTheme(Theme.THEME_LIGHT)
    assert Theme.currentTheme() == Theme.THEME_LIGHT
    assert Theme.PALETTES[Theme.THEME_LIGHT]["surface"] in app.styleSheet()
    assert win.themeButtons[Theme.THEME_LIGHT].isChecked()
    assert win.settings.value("theme") == Theme.THEME_LIGHT
    win.setViewMode("grid")
    win.grid.grab()  # paints every tile path with the light palette
    win.setTheme(Theme.THEME_DARK)
    assert Theme.PALETTES[Theme.THEME_DARK]["surface"] in app.styleSheet()


def testDropTilesOnBucketMovesThem(window, app, tmp_path):
    from UI.SidebarTree import BucketTree
    win, db, folderId, root = window
    target = tmp_path / "Sorted"
    target.mkdir()
    db.addBucket("Sorted", str(target))
    win.sidebar.reloadBuckets()
    fileId = win.model.fileId(0)
    source = db.getRow(fileId).path

    class FakeDrop:
        def __init__(self, mime):
            self.mime = mime

        def mimeData(self):
            return self.mime

    assert BucketTree.droppedIds(FakeDrop(win.model.mimeData([win.model.index(0, 0)]))) == [fileId]
    win.sidebar.filesDroppedOnBucket.emit(str(target), [fileId])
    win.pool.waitForDone(5000)
    app.processEvents()
    assert not os.path.exists(source)
    assert (target / os.path.basename(source)).exists()


def testTimelineStripSamplesAndScrubs(window, app):
    win, db, folderId, root = window
    win.setViewMode("grid")
    strip = win.filmstrip
    strip.resize(12 * 2 + 5 * 44, 80)  # room for 5 samples
    strip.resample()
    total = win.model.rowCount()
    assert strip.samples[0] == 0 and strip.samples[-1] == total - 1 and len(strip.samples) == 5
    assert len(win.broker.stripIds) == 5
    strip.grab()
    picked = []
    strip.rowPicked.connect(picked.append)
    strip.pick(strip.width() - 1)
    assert picked == [total - 1]
    assert win.currentFileId() == win.model.fileId(total - 1)


def testInspectorRows(window, app):
    win, db, folderId, root = window
    win.setCurrentRow(0)
    fields = win.inspector.fields
    assert fields["type"].text() == "JPEG Image (image/jpeg)"
    assert fields["size"].text().endswith(" B)")
    assert fields["status"].text() == "Unreviewed"
    win.inspector.pool.waitForDone(5000)
    app.processEvents()
    assert fields["taken"].text() == "—"  # generated JPEGs carry no EXIF capture date
    assert win.inspector.histogram.channels is not None and len(win.inspector.histogram.channels) == 3
