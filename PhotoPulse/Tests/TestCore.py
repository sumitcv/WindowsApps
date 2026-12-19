"""Unit tests for DB counters, scanner, duplicates, actions and thumbnail cache (no Qt needed)."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

import Actions
import Duplicates
import Scanner
import Thumbnails
from DB import STATUS_DELETE, STATUS_KEEP, PhotoDB


def writeFile(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture()
def library(tmp_path: Path):
    root = tmp_path / "Library"
    writeFile(root / "a.jpg", b"A" * 1000)
    writeFile(root / "b.JPG", b"B" * 2000)
    writeFile(root / "sub" / "c.png", b"C" * 3000)
    writeFile(root / "sub" / "clip.mp4", b"V" * 4000)
    writeFile(root / "sub" / "setup.exe", b"E" * 500)
    writeFile(root / "doc.pdf", b"P" * 700)
    writeFile(root / "skip" / "ignored.jpg", b"I" * 100)
    db = PhotoDB(tmp_path / "test.db")
    folderId = db.addWatchedFolder(str(root), excludes=["skip"])
    yield db, folderId, root, tmp_path
    db.close()


def scan(db: PhotoDB, folderId: int, **kwargs):
    return Scanner.scanFolder(db, db.watchedFolder(folderId), **kwargs)


def countsMatchReconcile(db: PhotoDB, folderId: int) -> None:
    before = db.folderCounts(folderId)
    after, _ = db.reconcileFolder(folderId, pruneMissing=False)
    assert before == after


# ------------------------------------------------------------------ scanner
def testClassify():
    assert Scanner.classify("x.JPEG") == (".jpeg", "photo")
    assert Scanner.classify("x.mkv") == (".mkv", "video")
    assert Scanner.classify("x.zip") == (".zip", "other")
    assert Scanner.classify("README") == ("", "other")


def testExcludes():
    assert Scanner.isExcluded(r"C:\a\node_modules", "node_modules", ["node_modules"])
    assert Scanner.isExcluded(r"C:\a\x.tmp", "x.tmp", ["*.TMP"])
    assert not Scanner.isExcluded(r"C:\a\x.jpg", "x.jpg", ["*.tmp", ""])
    absRoot = os.path.abspath("excl_root")
    assert Scanner.isExcluded(os.path.join(absRoot, "deep", "f.jpg"), "f.jpg", [absRoot])


def testScanBaselineCounts(library):
    db, folderId, _, _ = library
    result = scan(db, folderId, chunkSize=2)
    assert result.inserted == 6 and result.seen == 6
    counts = db.folderCounts(folderId)
    assert counts.mediaCount == 4 and counts.mediaBytes == 10000
    assert counts.otherCount == 2 and counts.otherBytes == 1200
    assert counts.totalCount == 6
    countsMatchReconcile(db, folderId)


def testRescanIsIdempotentAndAppliesAddDelta(library):
    db, folderId, root, _ = library
    scan(db, folderId)
    assert scan(db, folderId).inserted == 0
    writeFile(root / "new.webp", b"N" * 50)
    writeFile(root / "a.jpg", b"A" * 1500)  # grown
    os.utime(root / "a.jpg", (1, 1))
    result = scan(db, folderId)
    assert result.inserted == 1 and result.changed == 1
    counts = db.folderCounts(folderId)
    assert counts.mediaCount == 5 and counts.mediaBytes == 10000 + 50 + 500
    countsMatchReconcile(db, folderId)


def testScanOfflineFolder(tmp_path):
    db = PhotoDB(tmp_path / "o.db")
    folderId = db.addWatchedFolder(str(tmp_path / "missing_drive"))
    assert scan(db, folderId).offline
    db.close()


def testScanCancel(library):
    db, folderId, _, _ = library
    event = threading.Event()
    event.set()
    assert scan(db, folderId, cancelEvent=event).cancelled


def testParallelScanFolders(tmp_path):
    db = PhotoDB(tmp_path / "p.db")
    folders = []
    for name in ("DriveD", "DriveE", "DriveF"):
        for i in range(30):
            writeFile(tmp_path / name / f"img{i}.jpg", bytes([i]) * (i + 1))
        folders.append(db.watchedFolder(db.addWatchedFolder(str(tmp_path / name))))
    results = Scanner.scanFolders(db.path, folders)
    assert [r.inserted for r in results] == [30, 30, 30]
    assert db.allCounts().mediaCount == 90
    db.close()


# ----------------------------------------------------------- scope / query
def testScopeCountsForSubfolder(library):
    db, folderId, root, _ = library
    scan(db, folderId)
    sub = db.scopeCounts(folderId, str(root / "sub"))
    assert (sub.mediaCount, sub.otherCount, sub.mediaBytes) == (2, 1, 7000)
    assert db.scopeCounts(folderId, str(root)) == db.folderCounts(folderId)


def testQueryTabsKeepOtherOutOfTriage(library):
    db, folderId, root, _ = library
    scan(db, folderId)
    media = db.queryFileIds(folderId, None, "all")
    other = db.queryFileIds(folderId, None, "other")
    assert len(media) == 4 and len(other) == 2
    names = {r.name for r in db.getRows(other).values()}
    assert names == {"setup.exe", "doc.pdf"}
    assert len(db.queryFileIds(folderId, None, "all", kindFilter="video")) == 1
    assert len(db.queryFileIds(folderId, str(root / "sub"), "all")) == 2
    assert len(db.queryFileIds(folderId, None, "all", search="b.j")) == 1
    bySizeDesc = db.getRows(db.queryFileIds(folderId, None, "all", orderBy="size", descending=True))
    ordered = db.queryFileIds(folderId, None, "all", orderBy="size", descending=True)
    assert [bySizeDesc[i].size for i in ordered] == [4000, 3000, 2000, 1000]


def testSubfolderPrefixDoesNotMatchSibling(tmp_path):
    db = PhotoDB(tmp_path / "s.db")
    root = tmp_path / "Root"
    writeFile(root / "Trip" / "x.jpg", b"1")
    writeFile(root / "Trip2" / "y.jpg", b"2")
    folderId = db.addWatchedFolder(str(root))
    scan(db, folderId)
    assert len(db.queryFileIds(folderId, str(root / "Trip"), "all")) == 1
    db.close()


# --------------------------------------------------------- status deltas
def testStatusDeltas(library):
    db, folderId, _, _ = library
    scan(db, folderId)
    ids = db.queryFileIds(folderId, None, "all", orderBy="size")
    db.setStatus(ids[:2], STATUS_DELETE)
    counts = db.folderCounts(folderId)
    assert counts.queuedDelete == 2 and counts.queuedDeleteBytes == 3000
    db.setStatus(ids[:1], STATUS_KEEP)
    assert db.folderCounts(folderId).queuedDelete == 1
    db.setStatus(ids[:2], STATUS_DELETE)  # one already queued -> only +1
    assert db.folderCounts(folderId).queuedDelete == 2
    otherIds = db.queryFileIds(folderId, None, "other")
    assert db.setStatus(otherIds, STATUS_DELETE) == 0  # non-media never triaged
    assert len(db.queryFileIds(folderId, None, STATUS_DELETE)) == 2
    countsMatchReconcile(db, folderId)


def testToggleStar(library):
    db, folderId, _, _ = library
    scan(db, folderId)
    ids = db.queryFileIds(folderId, None, "all")[:2]
    db.toggleStar(ids)
    assert len(db.queryFileIds(folderId, None, "starred")) == 2
    db.toggleStar(ids)
    assert db.queryFileIds(folderId, None, "starred") == []


# ------------------------------------------------------------------- purge
def testPurgeUsesTrashAndAudits(library):
    db, folderId, root, tmp = library
    scan(db, folderId)
    ids = db.queryFileIds(folderId, None, "all", orderBy="size")
    db.setStatus(ids[:2], STATUS_DELETE)
    trashed: list[str] = []

    def fakeTrash(path: str) -> None:
        trashed.append(path)
        os.remove(path)

    result = Actions.purgeFiles(db, ids, trash=fakeTrash, auditDirectory=tmp / "audit")
    assert result.okCount == 2 and result.okBytes == 3000  # unqueued ids are skipped
    assert sorted(os.path.basename(p) for p in trashed) == ["a.jpg", "b.JPG"]
    counts = db.folderCounts(folderId)
    assert counts.mediaCount == 2 and counts.queuedDelete == 0 and counts.mediaBytes == 7000
    countsMatchReconcile(db, folderId)
    assert Path(result.csvPath).read_text(encoding="utf-8").count("purge") == 2
    payload = json.loads(Path(result.jsonPath).read_text(encoding="utf-8"))
    assert payload["okCount"] == 2
    assert db.conn.execute("SELECT COUNT(*) FROM auditLog WHERE action='purge'").fetchone()[0] == 2


def testPurgeFailureKeepsRow(library):
    db, folderId, _, tmp = library
    scan(db, folderId)
    ids = db.queryFileIds(folderId, None, "all")[:1]
    db.setStatus(ids, STATUS_DELETE)

    def brokenTrash(path: str) -> None:
        raise OSError("no recycle bin on this drive")

    result = Actions.purgeFiles(db, ids, trash=brokenTrash, auditDirectory=tmp / "audit")
    assert result.okCount == 0 and len(result.failed) == 1
    assert db.getRow(ids[0]) is not None
    assert db.folderCounts(folderId).queuedDelete == 1


# -------------------------------------------------------------------- move
def testMoveOutsideLibrary(library):
    db, folderId, root, tmp = library
    scan(db, folderId)
    target = tmp / "OtherDrive" / "Keepers"
    ids = db.queryFileIds(folderId, None, "all", orderBy="size")[:1]
    result = Actions.moveFiles(db, ids, str(target), auditDirectory=tmp / "audit")
    assert result.okCount == 1
    assert (target / "a.jpg").exists() and not (root / "a.jpg").exists()
    assert db.folderCounts(folderId).mediaCount == 3
    countsMatchReconcile(db, folderId)


def testMoveIntoOtherWatchedFolderRelocatesCounters(library):
    db, folderId, root, tmp = library
    scan(db, folderId)
    otherRoot = tmp / "Archive"
    otherRoot.mkdir()
    otherId = db.addWatchedFolder(str(otherRoot))
    ids = db.queryFileIds(folderId, None, "other")
    db.setStatus(db.queryFileIds(folderId, None, "all")[:1], STATUS_DELETE)
    queued = db.queryFileIds(folderId, None, STATUS_DELETE)
    Actions.moveFiles(db, ids + queued, str(otherRoot / "Bucket"), auditDirectory=tmp / "audit")
    assert db.folderCounts(otherId).otherCount == 2
    assert db.folderCounts(otherId).queuedDelete == 1
    assert db.folderCounts(folderId).otherCount == 0
    countsMatchReconcile(db, folderId)
    countsMatchReconcile(db, otherId)


def testMoveNameCollision(library):
    db, folderId, root, tmp = library
    scan(db, folderId)
    target = tmp / "T"
    writeFile(target / "a.jpg", b"existing")
    ids = [i for i, r in db.getRows(db.queryFileIds(folderId, None, "all")).items() if r.name == "a.jpg"]
    Actions.moveFiles(db, ids, str(target), auditDirectory=tmp / "audit")
    assert (target / "a (2).jpg").exists()


def testAddFilesDelta(library):
    db, folderId, root, _ = library
    scan(db, folderId)
    newFile = writeFile(root / "added.heic", b"H" * 10)
    assert Actions.addFiles(db, folderId, [str(newFile)]) == 1
    assert db.folderCounts(folderId).mediaCount == 5


def testReconcilePrunesMissing(library):
    db, folderId, root, _ = library
    scan(db, folderId)
    os.remove(root / "doc.pdf")
    counts, pruned = db.reconcileFolder(folderId)
    assert pruned == 1 and counts.otherCount == 1


# --------------------------------------------------------------- duplicates
def testDuplicatesSizePartialFull(tmp_path):
    db = PhotoDB(tmp_path / "d.db")
    root = tmp_path / "Dupes"
    big = os.urandom(300_000)
    writeFile(root / "one.jpg", big)
    writeFile(root / "copy" / "one_copy.jpg", big)
    tweaked = bytearray(big)
    tweaked[150_000] ^= 0xFF  # same size, same head/tail -> survives partial, fails SHA-256
    writeFile(root / "tweaked.jpg", bytes(tweaked))
    writeFile(root / "unique.jpg", os.urandom(1234))
    folderId = db.addWatchedFolder(str(root))
    scan(db, folderId)
    report = Duplicates.runDuplicateScan(db, [folderId])
    assert len(report.groups) == 1 and len(report.groups[0]) == 2
    assert report.reclaimableBytes == 300_000
    names = {r.name for r in db.getRows(db.queryFileIds(folderId, None, "dupes")).values()}
    assert names == {"one.jpg", "one_copy.jpg"}
    rows = db.getRows(report.groups[0])
    assert all(r.sha256 for r in rows.values())
    again = Duplicates.runDuplicateScan(db, [folderId])  # cached hashes
    assert again.groups and not any(u[2] for u in again.hashUpdates)
    db.close()


def testHardlinksAreNotDuplicates(tmp_path):
    root = tmp_path / "Links"
    original = writeFile(root / "orig.jpg", os.urandom(5000))
    link = root / "link.jpg"
    try:
        os.link(original, link)
    except (OSError, NotImplementedError):
        pytest.skip("hard links unsupported on this filesystem")
    db = PhotoDB(tmp_path / "h.db")
    folderId = db.addWatchedFolder(str(root))
    scan(db, folderId)
    report = Duplicates.runDuplicateScan(db, [folderId])
    assert report.groups == []
    assert len(report.hardlinkGroups) == 1
    db.close()


def testPickExtras():
    class Row:
        def __init__(self, id, starred, status, mtime, path):
            self.id, self.starred, self.status, self.mtime, self.path = id, starred, status, mtime, path

    groups = {
        1: [Row(1, 0, "unreviewed", 5, "x"), Row(2, 1, "unreviewed", 9, "y"), Row(3, 0, "keep", 1, "z")],
        2: [Row(4, 0, "unreviewed", 3, "long/path"), Row(5, 0, "unreviewed", 3, "p")],
    }
    assert sorted(Duplicates.pickExtras(groups)) == [1, 3, 4]


def testPurgeCollapsesSingletonDupGroups(tmp_path):
    db = PhotoDB(tmp_path / "c.db")
    root = tmp_path / "C"
    data = os.urandom(2048)
    writeFile(root / "a.jpg", data)
    writeFile(root / "b.jpg", data)
    folderId = db.addWatchedFolder(str(root))
    scan(db, folderId)
    group = Duplicates.runDuplicateScan(db, [folderId]).groups[0]
    db.setStatus(group[:1], STATUS_DELETE)
    Actions.purgeFiles(db, group[:1], trash=os.remove, auditDirectory=tmp_path / "audit")
    assert db.queryFileIds(folderId, None, "dupes") == []
    db.close()


# --------------------------------------------------------------- thumbnails
def testByteLRUEvictsByCost():
    cache = Thumbnails.ByteLRU(budget=100, costFn=lambda v: v)
    cache.put("a", 40)
    cache.put("b", 40)
    assert cache.get("a") == 40  # 'a' becomes most recent
    cache.put("c", 40)
    assert "b" not in cache and "a" in cache and "c" in cache
    assert cache.used == 80
    cache.put("huge", 500)
    assert "huge" not in cache
    cache.discard("a")
    assert cache.used == 40


def testCacheBudgetClamp():
    assert Thumbnails.clampCacheBudget(1) == Thumbnails.PIXMAP_CACHE_MIN
    assert Thumbnails.clampCacheBudget(10 ** 12) == Thumbnails.PIXMAP_CACHE_MAX


def testGenerateThumb(tmp_path):
    from PIL import Image

    src = tmp_path / "big.jpg"
    Image.new("RGB", (2000, 1000), (200, 30, 30)).save(src, "JPEG")
    st = src.stat()
    thumbPath, width, height = Thumbnails.generateThumb(str(src), "photo", st.st_size, st.st_mtime,
                                                        str(tmp_path / "thumbs"))
    assert (width, height) == (2000, 1000)
    with Image.open(thumbPath) as thumb:
        assert max(thumb.size) == Thumbnails.THUMB_SIZE
    again = Thumbnails.generateThumb(str(src), "photo", st.st_size, st.st_mtime, str(tmp_path / "thumbs"))
    assert again[0] == thumbPath


def testGenerateThumbCorruptFile(tmp_path):
    bad = writeFile(tmp_path / "bad.jpg", b"not an image")
    assert Thumbnails.generateThumb(str(bad), "photo", 12, 0, str(tmp_path / "t"))[0] is None


def testVideoThumbWithoutFfmpeg(tmp_path, monkeypatch):
    monkeypatch.setattr(Thumbnails, "findTool", lambda name: None)
    clip = writeFile(tmp_path / "v.mp4", b"\x00" * 64)
    assert Thumbnails.generateThumb(str(clip), "video", 64, 0, str(tmp_path / "t"))[0] is None


def testRssIsPositive():
    assert Thumbnails.getRssBytes() > 0


def testFormatters():
    assert Actions.formatExactBytes(1234567) == "1,234,567 B"
    assert Actions.formatBytes(512) == "512 B"
    assert Actions.formatBytes(1536) == "1.50 KB"


# ------------------------------------------------- all-tab hiding / breakdown
def testAllTabHidesQueuedDelete(library):
    db, folderId, _, _ = library
    scan(db, folderId)
    ids = db.queryFileIds(folderId, None, "all")
    db.setStatus(ids[:1], STATUS_DELETE)
    assert ids[0] not in db.queryFileIds(folderId, None, "all")
    assert db.queryFileIds(folderId, None, STATUS_DELETE) == ids[:1]
    row = db.getRow(ids[0])
    assert not PhotoDB.tabMatches(row, "all") and PhotoDB.tabMatches(row, STATUS_DELETE)
    assert PhotoDB.tabMatches(db.getRow(ids[1]), "all")


def testExtensionBreakdownAndCategories(library):
    db, folderId, root, _ = library
    scan(db, folderId)
    breakdown = db.extensionBreakdown(folderId, None)
    assert sum(r[2] for r in breakdown) == 6
    summary = {name: (count, size) for name, count, size in Scanner.summarizeCategories(breakdown)}
    assert summary == {"Images": (3, 6000), "Videos": (1, 4000), "PDF": (1, 700), "Programs": (1, 500)}
    sub = dict((n, c) for n, c, _ in Scanner.summarizeCategories(db.extensionBreakdown(folderId, str(root / "sub"))))
    assert sub == {"Images": 1, "Videos": 1, "Programs": 1}
    assert Scanner.categoryFor("other", ".docx") == "Documents"
    assert Scanner.categoryFor("other", ".xyz") == "Other"


def makeMp4(path: Path, created: int, timescale: int, duration: int) -> Path:
    """Minimal ftyp + moov/mvhd (version 0) file: enough for the header readers."""
    def box(kind: bytes, payload: bytes) -> bytes:
        return (8 + len(payload)).to_bytes(4, "big") + kind + payload

    mvhd = (b"\x00\x00\x00\x00" + created.to_bytes(4, "big") + created.to_bytes(4, "big")
            + timescale.to_bytes(4, "big") + duration.to_bytes(4, "big") + b"\x00" * 80)
    path.write_bytes(box(b"ftyp", b"isom\x00\x00\x02\x00isom") + box(b"moov", box(b"mvhd", mvhd)))
    return path


def testMp4CreationTimeAndDuration(tmp_path):
    epoch = 1_792_800_000
    clip = makeMp4(tmp_path / "clip.mp4", epoch + Scanner.MP4_EPOCH_OFFSET, 1000, 78_500)
    assert Scanner.mp4Duration(str(clip)) == 78.5
    assert Scanner.mp4CreationTime(str(clip)) == epoch
    assert Scanner.readDateTaken(str(clip), "video") == epoch
    blank = makeMp4(tmp_path / "blank.mov", 0, 600, 600)
    assert Scanner.mp4CreationTime(str(blank)) is None  # zero creation time = unknown, not 1904


def testReadDateTakenFromExif(tmp_path):
    from PIL import Image
    photo = tmp_path / "exif.jpg"
    exif = Image.Exif()
    exif[Scanner.EXIF_DATETIME] = "2020:01:01 00:00:00"
    exif.get_ifd(Scanner.EXIF_IFD)[Scanner.EXIF_DATETIME_ORIGINAL] = "2026:10:24 14:32:05"
    Image.new("RGB", (8, 8)).save(photo, exif=exif)
    import time as timeModule
    assert Scanner.readDateTaken(str(photo), "photo") == timeModule.mktime((2026, 10, 24, 14, 32, 5, 0, 0, -1))
    plain = tmp_path / "plain.jpg"
    Image.new("RGB", (8, 8)).save(plain)
    assert Scanner.readDateTaken(str(plain), "photo") is None


def testTypeLabels():
    assert Scanner.typeLabel("a.JPG", "photo") == "JPEG Image (image/jpeg)"
    assert Scanner.typeLabel("b.heic", "photo") == "HEIC Image (image/heic)"
    assert Scanner.typeLabel("c.mov", "video") == "MOV Video (video/quicktime)"


def testTabCounts(library):
    db, folderId, _, _ = library
    scan(db, folderId)
    ids = db.queryFileIds(folderId, None, "all", "media")
    Actions.setStatus(db, ids[:2], "keep")
    Actions.toggleStar(db, ids[:1])
    counts = db.tabCounts(folderId, None)
    assert counts == {"keep": 2, "starred": 1, "dupes": 0}
    assert db.tabCounts(None, None)["keep"] == 2


def testThemeTemplatesResolveEveryToken():
    import re
    from UI import Theme
    for name in Theme.PALETTES:
        sheet = Theme.styleSheet(name)
        assert not re.findall(r"@[A-Za-z]+", sheet), name
        assert Theme.PALETTES[name]["surface"] in sheet
    assert set(Theme.PALETTES[Theme.THEME_DARK]) == set(Theme.PALETTES[Theme.THEME_LIGHT])


def testHeifFallbackUsesShellThenFfmpeg(tmp_path, monkeypatch):
    from PIL import Image
    calls = []
    monkeypatch.setattr(Thumbnails, "registerHeif", lambda: False)
    monkeypatch.setattr(Thumbnails, "shellThumbnail",
                        lambda path, edge, cacheOnly: calls.append(cacheOnly) or (Image.new("RGB", (40, 30)) if not cacheOnly else None))
    src = tmp_path / "phone.heic"
    src.write_bytes(b"not really heic")
    out, _w, _h = Thumbnails.generateThumb(str(src), "photo", 15, 1.0, str(tmp_path / "thumbs"))
    assert out is not None and os.path.exists(out) and calls == [True, False]
