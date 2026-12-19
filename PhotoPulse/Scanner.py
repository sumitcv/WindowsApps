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
