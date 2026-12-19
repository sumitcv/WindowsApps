"""Chunked, iterative os.scandir walker.

Files are classified into photo / video / other by extension and flushed to
SQLite in chunks (SCAN_CHUNK entries) so memory stays flat on drives with
millions of files. Several watched folders (typically separate HDDs) are
scanned in parallel, one thread per drive.
"""
from __future__ import annotations

import fnmatch
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

from DB import KIND_OTHER, KIND_PHOTO, KIND_VIDEO, PhotoDB, WatchedFolder

SCAN_CHUNK = 800  # within the 500-1000 window: small enough for snappy progress, big enough for fast inserts

PHOTO_EXTS = frozenset({
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".heic", ".heif",
    ".avif", ".ico", ".dng", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2", ".raf", ".srw", ".pef",
})
VIDEO_EXTS = frozenset({
    ".mp4", ".m4v", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".webm", ".mpg", ".mpeg", ".3gp", ".mts",
    ".m2ts", ".ts", ".vob", ".ogv",
})
SKIP_DIR_NAMES = frozenset({"$recycle.bin", "system volume information", "$windows.~bt", "$windows.~ws"})

CATEGORY_IMAGES, CATEGORY_VIDEOS, CATEGORY_PDF = "Images", "Videos", "PDF"
CATEGORY_EXTS = {
    "Documents": frozenset({".doc", ".docx", ".odt", ".rtf", ".txt", ".md", ".xls", ".xlsx", ".ods", ".csv",
                            ".ppt", ".pptx", ".odp", ".epub"}),
    "Archives": frozenset({".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso", ".cab"}),
    "Programs": frozenset({".exe", ".msi", ".bat", ".cmd", ".ps1", ".dll", ".apk", ".jar"}),
    "Audio": frozenset({".mp3", ".wav", ".flac", ".aac", ".m4a", ".ogg", ".wma", ".opus"}),
}
CATEGORY_ORDER = (CATEGORY_IMAGES, CATEGORY_VIDEOS, CATEGORY_PDF, "Documents", "Archives", "Programs", "Audio",
                  "Other")

ProgressFn = Callable[[int, int, str], None]  # (folderId, filesSeen, currentDir)


def classify(name: str) -> tuple[str, str]:
    """Return (lowercase extension, kind) for a file name."""
    ext = os.path.splitext(name)[1].lower()
    if ext in PHOTO_EXTS:
        return ext, KIND_PHOTO
    if ext in VIDEO_EXTS:
        return ext, KIND_VIDEO
    return ext, KIND_OTHER


def categoryFor(kind: str, ext: str) -> str:
    """Human file category used by the folder breakdown."""
    if kind == KIND_PHOTO:
        return CATEGORY_IMAGES
    if kind == KIND_VIDEO:
        return CATEGORY_VIDEOS
    if ext == ".pdf":
        return CATEGORY_PDF
    for category, exts in CATEGORY_EXTS.items():
        if ext in exts:
            return category
    return "Other"


def summarizeCategories(breakdown: list[tuple[str, str, int, int]]) -> list[tuple[str, int, int]]:
    """Collapse (kind, ext, count, bytes) rows into (category, count, bytes) in CATEGORY_ORDER, skipping empties."""
    totals = {c: [0, 0] for c in CATEGORY_ORDER}
    for kind, ext, count, size in breakdown:
        bucket = totals[categoryFor(kind, ext)]
        bucket[0] += count
        bucket[1] += size
    return [(c, n, b) for c, (n, b) in totals.items() if n]


def isExcluded(path: str, name: str, patterns: list[str]) -> bool:
    """Exclude patterns match a bare name glob (e.g. '*.tmp', 'node_modules') or an absolute path prefix."""
    lowName = name.lower()
    lowPath = os.path.normcase(path)
    for pattern in patterns:
        pat = pattern.strip()
        if not pat:
            continue
        if os.path.isabs(pat):
            root = os.path.normcase(os.path.normpath(pat))
            if lowPath == root or lowPath.startswith(root.rstrip(os.sep) + os.sep):
                return True
        elif fnmatch.fnmatch(lowName, pat.lower()):
            return True
    return False


def isOnline(path: str) -> bool:
    try:
        return os.path.isdir(path)
    except OSError:
        return False


@dataclass
class ScanResult:
    folderId: int
    seen: int = 0
    inserted: int = 0
    changed: int = 0
    errors: list[str] = field(default_factory=list)
    offline: bool = False
    cancelled: bool = False


def scanFolder(db: PhotoDB, folder: WatchedFolder, cancelEvent: threading.Event | None = None,
               progress: ProgressFn | None = None, chunkSize: int = SCAN_CHUNK) -> ScanResult:
    result = ScanResult(folder.id)
    if not isOnline(folder.path):
        result.offline = True
        return result
    batch: list[tuple] = []

    def flush() -> None:
        if batch:
            inserted, changed = db.upsertScanBatch(folder.id, batch)
            result.inserted += inserted
            result.changed += changed
            batch.clear()

    stack = [os.path.normpath(folder.path)]
    while stack:
        if cancelEvent is not None and cancelEvent.is_set():
            result.cancelled = True
            break
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if (folder.includeSubfolders and entry.name.lower() not in SKIP_DIR_NAMES
                                    and not isExcluded(entry.path, entry.name, folder.excludes)):
                                stack.append(entry.path)
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        if isExcluded(entry.path, entry.name, folder.excludes):
                            continue
                        st = entry.stat(follow_symlinks=False)
                        ext, kind = classify(entry.name)
                        batch.append((entry.path, current, entry.name, ext, kind, st.st_size, st.st_mtime))
                        result.seen += 1
                        if len(batch) >= chunkSize:
                            flush()
                            if progress:
                                progress(folder.id, result.seen, current)
                            if cancelEvent is not None and cancelEvent.is_set():
                                result.cancelled = True
                                break
                    except OSError as exc:
                        result.errors.append(f"{entry.path}: {exc}")
        except OSError as exc:
            result.errors.append(f"{current}: {exc}")
        if result.cancelled:
            break
    flush()
    if progress:
        progress(folder.id, result.seen, folder.path)
    if not result.cancelled:
        db.markScanned(folder.id)
    return result


def scanFolders(dbPath: str, folders: list[WatchedFolder], cancelEvent: threading.Event | None = None,
                progress: ProgressFn | None = None, maxWorkers: int | None = None) -> list[ScanResult]:
    """Scan several watched folders concurrently; each worker owns its own SQLite connection."""
    if not folders:
        return []
    workers = maxWorkers or min(len(folders), max(2, os.cpu_count() or 4))

    def run(folder: WatchedFolder) -> ScanResult:
        db = PhotoDB(dbPath)
        try:
            return scanFolder(db, folder, cancelEvent, progress)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scan") as pool:
        return list(pool.map(run, folders))


def listSubdirs(path: str) -> list[str]:
    """Immediate child directories (sorted, case-insensitive) for lazy sidebar expansion."""
    out = []
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False) and entry.name.lower() not in SKIP_DIR_NAMES \
                            and not entry.name.startswith("$"):
                        out.append(entry.path)
                except OSError:
                    continue
    except OSError:
        return []
    return sorted(out, key=lambda p: os.path.basename(p).lower())


# ------------------------------------------------------------ video metadata
MP4_FAMILY = frozenset({".mp4", ".m4v", ".mov", ".3gp", ".3g2"})
MP4_CONTAINER_BOXES = frozenset({b"moov"})
MAX_BOX_SCAN = 64  # top-level boxes to walk before giving up (moov is usually within the first few)


def _readBoxHeader(fh) -> tuple[bytes, int, int] | None:
    """(type, payloadSize, headerSize) of the ISO-BMFF box at the current offset."""
    head = fh.read(8)
    if len(head) < 8:
        return None
    size, boxType = int.from_bytes(head[:4], "big"), head[4:8]
    headerSize = 8
    if size == 1:
        large = fh.read(8)
        if len(large) < 8:
            return None
        size, headerSize = int.from_bytes(large, "big"), 16
    elif size == 0:
        here = fh.tell()
        fh.seek(0, os.SEEK_END)
        size = fh.tell() - here + 8
        fh.seek(here)
    if size < headerSize:
        return None
    return boxType, size - headerSize, headerSize


def mp4Duration(path: str) -> float | None:
    """Duration from the moov/mvhd box. Reads only box headers plus ~100 bytes, so it is instant even on HDDs."""
    try:
        with open(path, "rb") as fh:
            for _ in range(MAX_BOX_SCAN):
                header = _readBoxHeader(fh)
                if header is None:
                    return None
                boxType, payload, _ = header
                if boxType not in MP4_CONTAINER_BOXES:
                    fh.seek(payload, os.SEEK_CUR)
                    continue
                end = fh.tell() + payload
                while fh.tell() < end:
                    child = _readBoxHeader(fh)
                    if child is None:
                        return None
                    childType, childPayload, _ = child
                    if childType != b"mvhd":
                        fh.seek(childPayload, os.SEEK_CUR)
                        continue
                    data = fh.read(min(childPayload, 40))
                    if data[:1] == b"\x01":
                        timescale = int.from_bytes(data[20:24], "big")
                        duration = int.from_bytes(data[24:32], "big")
                    else:
                        timescale = int.from_bytes(data[12:16], "big")
                        duration = int.from_bytes(data[16:20], "big")
                    return duration / timescale if timescale else None
                return None
    except OSError:
        return None
    return None


def aviDuration(path: str) -> float | None:
    """Duration from the AVI main header (microseconds per frame x total frames)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(256)
    except OSError:
        return None
    if head[:4] != b"RIFF" or head[8:12] != b"AVI ":
        return None
    pos = head.find(b"avih")
    if pos < 0 or len(head) < pos + 8 + 20:
        return None
    data = head[pos + 8:pos + 8 + 20]
    microSecPerFrame = int.from_bytes(data[0:4], "little")
    totalFrames = int.from_bytes(data[16:20], "little")
    return microSecPerFrame * totalFrames / 1_000_000 if microSecPerFrame and totalFrames else None


def readVideoDuration(path: str) -> float | None:
    """Best-effort container-header duration (MP4/MOV/3GP, AVI); None for other or damaged files."""
    ext = os.path.splitext(path)[1].lower()
    if ext in MP4_FAMILY:
        return mp4Duration(path)
    if ext == ".avi":
        return aviDuration(path)
    return None


def formatDuration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return ""
    total = int(round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


# ---------------------------------------------------------------- scan state
SCAN_STATE_SCANNED = "scanned"
SCAN_STATE_SCANNING = "scanning"
SCAN_STATE_NOT_SCANNED = "notScanned"
SCAN_STATE_INCOMPLETE = "incomplete"    # an earlier scan was cancelled / interrupted
SCAN_STATE_OFFLINE = "offline"          # never scanned and the drive is not connected
SCAN_STATE_PARTIAL = "partial"          # "All folders" scope with some folders still unscanned


@dataclass
class ScopeScanStatus:
    state: str
    label: str = ""
    pending: list[WatchedFolder] = field(default_factory=list)  # online, never-scanned folders in scope

    @property
    def hasCounts(self) -> bool:
        """False when the header should say "Not scanned yet" rather than show zero counts."""
        return self.state in (SCAN_STATE_SCANNED, SCAN_STATE_PARTIAL)


def scopeScanStatus(folders: list[WatchedFolder], folderId: int | None, scanningIds: set[int] | None = None,
                    indexedFiles: int = 0, scanningSeen: int = 0) -> ScopeScanStatus:
    """Describe whether the active scope (one watched folder, or all of them) has been indexed."""
    scanningIds = scanningIds or set()
    inScope = folders if folderId is None else [f for f in folders if f.id == folderId]
    if not inScope:
        return ScopeScanStatus(SCAN_STATE_SCANNED)
    never = [f for f in inScope if f.lastScanAt is None]
    pending = [f for f in never if f.id not in scanningIds and isOnline(f.path)]
    if any(f.id in scanningIds for f in inScope):
        found = f" — {scanningSeen:,} files found so far" if scanningSeen else ""
        return ScopeScanStatus(SCAN_STATE_SCANNING, f"Scanning{found}…", pending)
    if not never:
        return ScopeScanStatus(SCAN_STATE_SCANNED)
    if len(never) < len(inScope):
        return ScopeScanStatus(SCAN_STATE_PARTIAL, f"{len(never)} of {len(inScope)} folders not scanned yet", pending)
    if not pending:
        return ScopeScanStatus(SCAN_STATE_OFFLINE, "Not scanned yet — drive offline", pending)
    if indexedFiles:
        return ScopeScanStatus(SCAN_STATE_INCOMPLETE,
                               f"Scan incomplete — {indexedFiles:,} files indexed so far", pending)
    return ScopeScanStatus(SCAN_STATE_NOT_SCANNED, "Not scanned yet", pending)
