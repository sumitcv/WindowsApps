"""Streaming duplicate finder: size -> partial hash -> full SHA-256.

* Only files that share an exact byte size are ever read.
* Hard links (same volume + file index) are the *same* data on disk, so they
  are collapsed to one representative and never reported as duplicates
  (deleting one would free no space).
* Hashing runs on a thread pool: hashlib releases the GIL for large updates,
  so all cores / disks are kept busy.
* Hashes are cached in SQLite keyed by mtime so re-runs are near-instant.
"""
from __future__ import annotations

import hashlib
import os
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence

PARTIAL_BYTES = 64 * 1024
READ_CHUNK = 1024 * 1024

ProgressFn = Callable[[str, int, int], None]  # (stage, done, total)


def partialHash(path: str, size: int) -> str:
    """SHA-256 of the first and last PARTIAL_BYTES plus the size."""
    digest = hashlib.sha256(str(size).encode())
    with open(path, "rb") as fh:
        digest.update(fh.read(PARTIAL_BYTES))
        if size > PARTIAL_BYTES * 2:
            fh.seek(-PARTIAL_BYTES, os.SEEK_END)
            digest.update(fh.read(PARTIAL_BYTES))
    return digest.hexdigest()


def fullHash(path: str, cancelEvent: threading.Event | None = None) -> str | None:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            if cancelEvent is not None and cancelEvent.is_set():
                return None
            block = fh.read(READ_CHUNK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def fileIdentity(path: str) -> tuple[int, int] | None:
    """(device, inode/file-index). Equal identities mean hard links to one file."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not st.st_ino:
        return None
    return st.st_dev, st.st_ino


@dataclass
class Candidate:
    id: int
    path: str
    size: int
    mtime: float
    partial: str | None = None
    sha: str | None = None
    hashMtime: float | None = None

    @property
    def hashesFresh(self) -> bool:
        return self.hashMtime is not None and abs(self.hashMtime - self.mtime) < 1e-3


@dataclass
class DupReport:
    groups: list[list[int]] = field(default_factory=list)  # ids, one group per identical content
    hardlinkGroups: list[list[int]] = field(default_factory=list)
    hashUpdates: list[tuple[int, str | None, str | None, float]] = field(default_factory=list)
    reclaimableBytes: int = 0
    errors: list[str] = field(default_factory=list)
    cancelled: bool = False


def findDuplicates(candidates: Iterable[Candidate], workers: int | None = None,
                   cancelEvent: threading.Event | None = None, progress: ProgressFn | None = None) -> DupReport:
    report = DupReport()
    workers = workers or max(2, (os.cpu_count() or 4))
    bySize: dict[int, list[Candidate]] = defaultdict(list)
    for cand in candidates:
        if cand.size > 0:
            bySize[cand.size].append(cand)
    sizeGroups = [g for g in bySize.values() if len(g) > 1]

    def cancelled() -> bool:
        return cancelEvent is not None and cancelEvent.is_set()

    # Stage 1: hard-link collapse.
    distinctGroups: list[list[Candidate]] = []
    flat = [c for g in sizeGroups for c in g]
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dupstat") as pool:
        identities = dict(zip((c.id for c in flat), pool.map(lambda c: fileIdentity(c.path), flat)))
    for group in sizeGroups:
        byIdentity: dict[tuple[int, int] | int, list[Candidate]] = defaultdict(list)
        for cand in group:
            ident = identities.get(cand.id)
            byIdentity[ident if ident is not None else -cand.id].append(cand)
        reps = []
        for linked in byIdentity.values():
            if len(linked) > 1:
                report.hardlinkGroups.append([c.id for c in linked])
            reps.append(linked[0])
        if len(reps) > 1:
            distinctGroups.append(reps)
    if progress:
        progress("size", len(flat), len(flat))

    # Stage 2: partial hash.
    needPartial = [c for g in distinctGroups for c in g if not (c.hashesFresh and c.partial)]
    done = 0

    def doPartial(cand: Candidate) -> None:
        if cancelled():
            return
        try:
            cand.partial = partialHash(cand.path, cand.size)
            cand.sha = None
            cand.hashMtime = cand.mtime
            report.hashUpdates.append((cand.id, cand.partial, None, cand.mtime))
        except OSError as exc:
            report.errors.append(f"{cand.path}: {exc}")
            cand.partial = None

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="duppart") as pool:
        for _ in pool.map(doPartial, needPartial):
            done += 1
            if progress and done % 50 == 0:
                progress("partial", done, len(needPartial))
    if cancelled():
        report.cancelled = True
        return report

    partialGroups: list[list[Candidate]] = []
    for group in distinctGroups:
        byPartial: dict[str, list[Candidate]] = defaultdict(list)
        for cand in group:
            if cand.partial:
                byPartial[cand.partial].append(cand)
        partialGroups.extend(g for g in byPartial.values() if len(g) > 1)

    # Stage 3: full SHA-256 (streaming).
    needFull = [c for g in partialGroups for c in g if not (c.hashesFresh and c.sha)]
    done = 0

    def doFull(cand: Candidate) -> None:
        if cancelled():
            return
        try:
            sha = fullHash(cand.path, cancelEvent)
            if sha:
                cand.sha = sha
                report.hashUpdates.append((cand.id, cand.partial, sha, cand.mtime))
        except OSError as exc:
            report.errors.append(f"{cand.path}: {exc}")

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dupfull") as pool:
        for _ in pool.map(doFull, needFull):
            done += 1
            if progress:
                progress("sha256", done, len(needFull))
    if cancelled():
        report.cancelled = True
        return report

    for group in partialGroups:
        bySha: dict[str, list[Candidate]] = defaultdict(list)
        for cand in group:
            if cand.sha:
                bySha[cand.sha].append(cand)
        for same in bySha.values():
            if len(same) > 1:
                report.groups.append([c.id for c in same])
                report.reclaimableBytes += same[0].size * (len(same) - 1)
    return report


def pickExtras(groupRows: dict[int, list]) -> list[int]:
    """For each duplicate group pick the copy to keep and return the ids of the extras.

    Keeper preference: starred, then already marked 'keep', then oldest mtime,
    then shortest path. Works on any objects with id/starred/status/mtime/path.
    """
    extras: list[int] = []
    for rows in groupRows.values():
        if len(rows) < 2:
            continue
        keeper = min(rows, key=lambda r: (-int(bool(r.starred)), r.status != "keep", r.mtime, len(r.path), r.id))
        extras.extend(r.id for r in rows if r.id != keeper.id)
    return extras


def candidatesFromRows(rows: Sequence[tuple]) -> list[Candidate]:
    """Rows from PhotoDB.hashCandidates(): (id, path, size, mtime, partialHash, sha256, hashMtime)."""
    return [Candidate(*row) for row in rows]


def runDuplicateScan(db, folderIds: Sequence[int] | None = None, cancelEvent: threading.Event | None = None,
                     progress: ProgressFn | None = None, workers: int | None = None) -> DupReport:
    report = findDuplicates(candidatesFromRows(db.hashCandidates(folderIds)), workers, cancelEvent, progress)
    if report.hashUpdates:
        db.storeHashes(report.hashUpdates)
    if not report.cancelled:
        db.storeDupGroups(report.groups, folderIds)
    return report
