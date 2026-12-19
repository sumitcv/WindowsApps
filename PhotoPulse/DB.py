"""SQLite persistence for PhotoPulse.

Every connection runs in WAL mode so the UI thread can read while scan /
duplicate workers write through their own PhotoDB instance.

Folder counters (folderStats) are a baseline built during scans and then
maintained with O(1) atomic deltas on every Add / Move / Purge / status
change. They are only recomputed from scratch by reconcileFolder(), which
the UI exposes as a manual "Reconcile" button.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Sequence

APP_NAME = "PhotoPulse"
STATUS_UNREVIEWED = "unreviewed"
STATUS_KEEP = "keep"
STATUS_DELETE = "delete"
VALID_STATUSES = (STATUS_UNREVIEWED, STATUS_KEEP, STATUS_DELETE)
KIND_PHOTO = "photo"
KIND_VIDEO = "video"
KIND_OTHER = "other"
MEDIA_KINDS = (KIND_PHOTO, KIND_VIDEO)
SQL_CHUNK = 900  # stay below SQLite's 999 bound-parameter default

STAT_COLUMNS = ("mediaCount", "mediaBytes", "otherCount", "otherBytes", "queuedDelete", "queuedDeleteBytes")

FILE_COLUMNS = (
    "id", "folderId", "path", "dirPath", "name", "ext", "kind", "size", "mtime",
    "width", "height", "status", "starred", "sha256", "dupGroup",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS watchedFolders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    includeSubfolders INTEGER NOT NULL DEFAULT 1,
    excludes TEXT NOT NULL DEFAULT '[]',
    addedAt REAL NOT NULL,
    lastScanAt REAL
);
CREATE TABLE IF NOT EXISTS targetBuckets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    sortOrder INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    folderId INTEGER NOT NULL REFERENCES watchedFolders(id) ON DELETE CASCADE,
    path TEXT NOT NULL UNIQUE COLLATE NOCASE,
    dirPath TEXT NOT NULL COLLATE NOCASE,
    name TEXT NOT NULL,
    ext TEXT NOT NULL,
    kind TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    width INTEGER,
    height INTEGER,
    status TEXT NOT NULL DEFAULT 'unreviewed',
    starred INTEGER NOT NULL DEFAULT 0,
    partialHash TEXT,
    sha256 TEXT,
    hashMtime REAL,
    dupGroup INTEGER
);
CREATE INDEX IF NOT EXISTS idxFilesFolder ON files(folderId, kind, status);
CREATE INDEX IF NOT EXISTS idxFilesDir ON files(dirPath);
CREATE INDEX IF NOT EXISTS idxFilesSize ON files(size);
CREATE INDEX IF NOT EXISTS idxFilesDup ON files(dupGroup);
CREATE INDEX IF NOT EXISTS idxFilesStarred ON files(folderId) WHERE starred = 1;
CREATE TABLE IF NOT EXISTS folderStats (
    folderId INTEGER PRIMARY KEY REFERENCES watchedFolders(id) ON DELETE CASCADE,
    mediaCount INTEGER NOT NULL DEFAULT 0,
    mediaBytes INTEGER NOT NULL DEFAULT 0,
    otherCount INTEGER NOT NULL DEFAULT 0,
    otherBytes INTEGER NOT NULL DEFAULT 0,
    queuedDelete INTEGER NOT NULL DEFAULT 0,
    queuedDeleteBytes INTEGER NOT NULL DEFAULT 0,
    reconciledAt REAL
);
CREATE TABLE IF NOT EXISTS auditLog (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    action TEXT NOT NULL,
    srcPath TEXT NOT NULL,
    dstPath TEXT,
    size INTEGER,
    sha256 TEXT,
    result TEXT NOT NULL
);
"""


def appDataDir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / ".config")
    path = Path(base) / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def defaultDbPath() -> Path:
    return appDataDir() / "photopulse.db"


def normDir(path: str) -> str:
    """Normalised directory key used for prefix (scope) queries."""
    return os.path.normcase(os.path.normpath(path))


@dataclass
class WatchedFolder:
    id: int
    path: str
    label: str
    includeSubfolders: bool
    excludes: list[str]
    lastScanAt: float | None

    @property
    def displayName(self) -> str:
        return self.label or self.path


@dataclass
class TargetBucket:
    id: int
    name: str
    path: str


@dataclass
class ScopeCounts:
    mediaCount: int = 0
    mediaBytes: int = 0
    otherCount: int = 0
    otherBytes: int = 0
    queuedDelete: int = 0
    queuedDeleteBytes: int = 0

    @property
    def totalCount(self) -> int:
        return self.mediaCount + self.otherCount

    @property
    def totalBytes(self) -> int:
        return self.mediaBytes + self.otherBytes

    def add(self, other: "ScopeCounts") -> None:
        for col in STAT_COLUMNS:
            setattr(self, col, getattr(self, col) + getattr(other, col))


@dataclass
class FileRow:
    id: int
    folderId: int
    path: str
    dirPath: str
    name: str
    ext: str
    kind: str
    size: int
    mtime: float
    width: int | None
    height: int | None
    status: str
    starred: int
    sha256: str | None
    dupGroup: int | None

    @property
    def isMedia(self) -> bool:
        return self.kind in MEDIA_KINDS


def chunked(seq: Sequence, size: int = SQL_CHUNK) -> Iterator[Sequence]:
    for start in range(0, len(seq), size):
        yield seq[start:start + size]


class PhotoDB:
    """Thin, thread-confined wrapper around one SQLite connection."""

    def __init__(self, path: str | os.PathLike | None = None):
        self.path = str(path or defaultDbPath())
        self.conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA busy_timeout=30000")
            self.conn.execute("PRAGMA temp_store=MEMORY")
            self.conn.executescript(SCHEMA)

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    # ------------------------------------------------------------ transactions
    def transaction(self):
        return _Transaction(self)

    # --------------------------------------------------------- watched folders
    def addWatchedFolder(self, path: str, includeSubfolders: bool = True,
                         excludes: Iterable[str] = (), label: str = "") -> int:
        path = os.path.normpath(path)
        with self.transaction() as cur:
            cur.execute(
                "INSERT OR IGNORE INTO watchedFolders(path, label, includeSubfolders, excludes, addedAt) "
                "VALUES (?,?,?,?,?)",
                (path, label, int(includeSubfolders), json.dumps(list(excludes)), time.time()),
            )
            folderId = cur.execute("SELECT id FROM watchedFolders WHERE path=?", (path,)).fetchone()[0]
            cur.execute("INSERT OR IGNORE INTO folderStats(folderId) VALUES (?)", (folderId,))
        return folderId

    def updateWatchedFolder(self, folderId: int, includeSubfolders: bool | None = None,
                            excludes: Iterable[str] | None = None, label: str | None = None) -> None:
        sets, args = [], []
        if includeSubfolders is not None:
            sets.append("includeSubfolders=?")
            args.append(int(includeSubfolders))
        if excludes is not None:
            sets.append("excludes=?")
            args.append(json.dumps(list(excludes)))
        if label is not None:
            sets.append("label=?")
            args.append(label)
        if sets:
            with self.transaction() as cur:
                cur.execute(f"UPDATE watchedFolders SET {', '.join(sets)} WHERE id=?", (*args, folderId))

    def removeWatchedFolder(self, folderId: int) -> None:
        with self.transaction() as cur:
            cur.execute("DELETE FROM files WHERE folderId=?", (folderId,))
            cur.execute("DELETE FROM folderStats WHERE folderId=?", (folderId,))
            cur.execute("DELETE FROM watchedFolders WHERE id=?", (folderId,))

    def markScanned(self, folderId: int) -> None:
        with self.transaction() as cur:
            cur.execute("UPDATE watchedFolders SET lastScanAt=? WHERE id=?", (time.time(), folderId))

    def watchedFolders(self) -> list[WatchedFolder]:
        with self.lock:
            rows = self.conn.execute("SELECT * FROM watchedFolders ORDER BY path").fetchall()
        return [
            WatchedFolder(r["id"], r["path"], r["label"], bool(r["includeSubfolders"]),
                          json.loads(r["excludes"] or "[]"), r["lastScanAt"])
            for r in rows
        ]

    def watchedFolder(self, folderId: int) -> WatchedFolder | None:
        return next((f for f in self.watchedFolders() if f.id == folderId), None)

    def folderForPath(self, path: str) -> WatchedFolder | None:
        """Most specific watched folder that contains *path* (or None)."""
        key = normDir(path)
        best = None
        for folder in self.watchedFolders():
            root = normDir(folder.path)
            if key == root or key.startswith(root.rstrip(os.sep) + os.sep):
                if best is None or len(root) > len(normDir(best.path)):
                    best = folder
        return best

    # ----------------------------------------------------------- target buckets
    def addBucket(self, name: str, path: str) -> int:
        path = os.path.normpath(path)
        with self.transaction() as cur:
            order = cur.execute("SELECT COALESCE(MAX(sortOrder), 0) + 1 FROM targetBuckets").fetchone()[0]
            cur.execute("INSERT OR IGNORE INTO targetBuckets(name, path, sortOrder) VALUES (?,?,?)",
                        (name, path, order))
            return cur.execute("SELECT id FROM targetBuckets WHERE path=?", (path,)).fetchone()[0]

    def removeBucket(self, bucketId: int) -> None:
        with self.transaction() as cur:
            cur.execute("DELETE FROM targetBuckets WHERE id=?", (bucketId,))

    def buckets(self) -> list[TargetBucket]:
        with self.lock:
            rows = self.conn.execute("SELECT id, name, path FROM targetBuckets ORDER BY sortOrder, id").fetchall()
        return [TargetBucket(r["id"], r["name"], r["path"]) for r in rows]

    # -------------------------------------------------------------- counters
    @staticmethod
    def applyDelta(cur: sqlite3.Cursor, folderId: int, **deltas: int) -> None:
        """O(1) atomic counter update; must be called inside a transaction."""
        parts, args = [], []
        for col, value in deltas.items():
            if col not in STAT_COLUMNS:
                raise ValueError(f"unknown counter {col}")
            if value:
                parts.append(f"{col} = MAX(0, {col} + ?)")
                args.append(int(value))
        if parts:
            cur.execute("INSERT OR IGNORE INTO folderStats(folderId) VALUES (?)", (folderId,))
            cur.execute(f"UPDATE folderStats SET {', '.join(parts)} WHERE folderId=?", (*args, folderId))

    @staticmethod
    def deltaForRow(kind: str, size: int, status: str, sign: int) -> dict[str, int]:
        """Counter delta produced by adding (sign=+1) or removing (sign=-1) one file."""
        delta: dict[str, int] = {}
        if kind in MEDIA_KINDS:
            delta["mediaCount"] = sign
            delta["mediaBytes"] = sign * size
        else:
            delta["otherCount"] = sign
            delta["otherBytes"] = sign * size
        if status == STATUS_DELETE:
            delta["queuedDelete"] = sign
            delta["queuedDeleteBytes"] = sign * size
        return delta

    def folderCounts(self, folderId: int) -> ScopeCounts:
        with self.lock:
            row = self.conn.execute("SELECT * FROM folderStats WHERE folderId=?", (folderId,)).fetchone()
        if row is None:
            return ScopeCounts()
        return ScopeCounts(*(row[c] for c in STAT_COLUMNS))

    def allCounts(self) -> ScopeCounts:
        total = ScopeCounts()
        for folder in self.watchedFolders():
            total.add(self.folderCounts(folder.id))
        return total

    def scopeCounts(self, folderId: int | None, dirPrefix: str | None) -> ScopeCounts:
        """Counts for the active scope.

        Watched-folder roots use the O(1) baseline counters; a sub-folder scope
        uses an indexed dirPath range query.
        """
        if folderId is None:
            return self.allCounts()
        folder = self.watchedFolder(folderId)
        if folder is None:
            return ScopeCounts()
        if dirPrefix is None or normDir(dirPrefix) == normDir(folder.path):
            return self.folderCounts(folderId)
        where, args = self._dirClause(dirPrefix)
        sql = (
            "SELECT "
            "SUM(kind IN ('photo','video')), SUM(CASE WHEN kind IN ('photo','video') THEN size ELSE 0 END), "
            "SUM(kind='other'), SUM(CASE WHEN kind='other' THEN size ELSE 0 END), "
            "SUM(status='delete'), SUM(CASE WHEN status='delete' THEN size ELSE 0 END) "
            f"FROM files WHERE folderId=? AND {where}"
        )
        with self.lock:
            row = self.conn.execute(sql, (folderId, *args)).fetchone()
        return ScopeCounts(*(int(v or 0) for v in row))

    def tabCounts(self, folderId: int | None, dirPrefix: str | None) -> dict[str, int]:
        """Keep / Starred / Dupes chip counts for the scope (media only).

        Index-only lookups (folder+kind+status, the partial starred index and
        dupGroup), so they stay cheap on million-file libraries; Unreviewed is
        derived from the O(1) counters: media - queued - keep.
        """
        where, args = ["kind IN ('photo','video')"], []
        if folderId is not None:
            where.append("folderId = ?")
            args.append(folderId)
            folder = self.watchedFolder(folderId)
            if dirPrefix and folder is not None and normDir(dirPrefix) != normDir(folder.path):
                clause, clauseArgs = self._dirClause(dirPrefix)
                where.append(clause)
                args.extend(clauseArgs)
        scope = " AND ".join(where)
        counts = {}
        with self.lock:
            for key, extra in (("keep", "status = 'keep'"), ("starred", "starred = 1"),
                               ("dupes", "dupGroup IS NOT NULL")):
                counts[key] = int(self.conn.execute(f"SELECT COUNT(*) FROM files WHERE {scope} AND {extra}",
                                                    args).fetchone()[0])
        return counts

    def reconcileFolder(self, folderId: int, pruneMissing: bool = True) -> tuple[ScopeCounts, int]:
        """Drop rows whose file vanished and rebuild the folder's baseline counters."""
        pruned = 0
        if pruneMissing:
            missing: list[int] = []
            with self.lock:
                rows = self.conn.execute("SELECT id, path FROM files WHERE folderId=?", (folderId,)).fetchall()
            for row in rows:
                if not os.path.exists(row["path"]):
                    missing.append(row["id"])
            with self.transaction() as cur:
                for part in chunked(missing):
                    cur.execute(f"DELETE FROM files WHERE id IN ({','.join('?' * len(part))})", tuple(part))
            pruned = len(missing)
        with self.transaction() as cur:
            row = cur.execute(
                "SELECT "
                "COALESCE(SUM(kind IN ('photo','video')),0), "
                "COALESCE(SUM(CASE WHEN kind IN ('photo','video') THEN size ELSE 0 END),0), "
                "COALESCE(SUM(kind='other'),0), COALESCE(SUM(CASE WHEN kind='other' THEN size ELSE 0 END),0), "
                "COALESCE(SUM(status='delete'),0), COALESCE(SUM(CASE WHEN status='delete' THEN size ELSE 0 END),0) "
                "FROM files WHERE folderId=?", (folderId,)).fetchone()
            cur.execute("INSERT OR IGNORE INTO folderStats(folderId) VALUES (?)", (folderId,))
            cur.execute(
                "UPDATE folderStats SET mediaCount=?, mediaBytes=?, otherCount=?, otherBytes=?, "
                "queuedDelete=?, queuedDeleteBytes=?, reconciledAt=? WHERE folderId=?",
                (*row, time.time(), folderId))
        return self.folderCounts(folderId), pruned

    # ----------------------------------------------------------------- files
    def upsertScanBatch(self, folderId: int, entries: Sequence[tuple]) -> tuple[int, int]:
        """Insert / refresh a chunk of scanned files.

        *entries* holds (path, dirPath, name, ext, kind, size, mtime) tuples.
        Returns (insertedCount, changedCount) and applies counter deltas for
        exactly those rows in the same transaction.
        """
        if not entries:
            return 0, 0
        inserted = changed = 0
        delta = {c: 0 for c in STAT_COLUMNS}
        with self.transaction() as cur:
            existing: dict[str, sqlite3.Row] = {}
            paths = [e[0] for e in entries]
            for part in chunked(paths):
                for row in cur.execute(
                        f"SELECT id, path, kind, size, mtime, status FROM files "
                        f"WHERE path IN ({','.join('?' * len(part))})", tuple(part)):
                    existing[os.path.normcase(row["path"])] = row
            newRows = []
            for entry in entries:
                path, dirPath, name, ext, kind, size, mtime = entry
                old = existing.get(os.path.normcase(path))
                if old is None:
                    newRows.append((folderId, path, dirPath, name, ext, kind, size, mtime))
                    for col, val in self.deltaForRow(kind, size, STATUS_UNREVIEWED, +1).items():
                        delta[col] += val
                    inserted += 1
                elif old["size"] != size or abs(old["mtime"] - mtime) > 1e-3:
                    cur.execute(
                        "UPDATE files SET size=?, mtime=?, sha256=NULL, partialHash=NULL, hashMtime=NULL, "
                        "dupGroup=NULL, width=NULL, height=NULL WHERE id=?", (size, mtime, old["id"]))
                    for col, val in self.deltaForRow(old["kind"], old["size"], old["status"], -1).items():
                        delta[col] += val
                    for col, val in self.deltaForRow(kind, size, old["status"], +1).items():
                        delta[col] += val
                    changed += 1
            if newRows:
                cur.executemany(
                    "INSERT OR IGNORE INTO files(folderId, path, dirPath, name, ext, kind, size, mtime) "
                    "VALUES (?,?,?,?,?,?,?,?)", newRows)
            self.applyDelta(cur, folderId, **delta)
        return inserted, changed

    def _dirClause(self, dirPrefix: str, recursive: bool = True) -> tuple[str, tuple]:
        key = os.path.normpath(dirPrefix)
        if not recursive:
            return "dirPath = ?", (key,)
        sub = key.rstrip("\\/") + os.sep
        return "(dirPath = ? OR (dirPath >= ? AND dirPath < ?))", (key, sub, sub + "\U0010ffff")

    def queryFileIds(self, folderId: int | None = None, dirPrefix: str | None = None, tab: str = "all",
                     kindFilter: str = "media", search: str = "", orderBy: str = "name",
                     descending: bool = False) -> list[int]:
        """Return ordered ids for the current scope / tab / filter.

        tab: all (everything except queued-for-delete) | unreviewed | keep | delete | dupes | starred | other
        kindFilter: media | photo | video (ignored on the 'other' tab)
        """
        where, args = [], []
        if folderId is not None:
            where.append("folderId = ?")
            args.append(folderId)
        if dirPrefix:
            clause, clauseArgs = self._dirClause(dirPrefix)
            where.append(clause)
            args.extend(clauseArgs)
        if tab == "other":
            where.append("kind = 'other'")
        else:
            if kindFilter in MEDIA_KINDS:
                where.append("kind = ?")
                args.append(kindFilter)
            else:
                where.append("kind IN ('photo','video')")
            if tab == "all":
                where.append("status != 'delete'")  # queued items leave All; they live in the Delete tab
            elif tab in (STATUS_UNREVIEWED, STATUS_KEEP, STATUS_DELETE):
                where.append("status = ?")
                args.append(tab)
            elif tab == "dupes":
                where.append("dupGroup IS NOT NULL")
            elif tab == "starred":
                where.append("starred = 1")
        if search:
            where.append("name LIKE ? ESCAPE '\\'")
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            args.append(f"%{escaped}%")
        orderCols = {
            "name": "name COLLATE NOCASE", "size": "size", "mtime": "mtime", "ext": "ext",
            "status": "status", "kind": "kind", "folder": "dirPath", "starred": "starred",
            "dims": "COALESCE(width,0)*COALESCE(height,0)", "sha256": "sha256",
        }
        order = orderCols.get(orderBy, "name COLLATE NOCASE")
        direction = "DESC" if descending else "ASC"
        if tab == "dupes":
            order = f"dupGroup, {order}"
        sql = f"SELECT id FROM files WHERE {' AND '.join(where) or '1'} ORDER BY {order} {direction}, id"
        with self.lock:
            return [r[0] for r in self.conn.execute(sql, args)]

    @staticmethod
    def tabMatches(row: FileRow, tab: str, kindFilter: str = "media") -> bool:
        """Whether *row* still belongs in *tab* after a triage change (mirrors queryFileIds)."""
        if tab == "other":
            return row.kind == KIND_OTHER
        if row.kind not in MEDIA_KINDS or (kindFilter in MEDIA_KINDS and row.kind != kindFilter):
            return False
        if tab == "all":
            return row.status != STATUS_DELETE
        if tab in VALID_STATUSES:
            return row.status == tab
        if tab == "starred":
            return bool(row.starred)
        if tab == "dupes":
            return row.dupGroup is not None
        return True

    def extensionBreakdown(self, folderId: int | None, dirPrefix: str | None) -> list[tuple[str, str, int, int]]:
        """(kind, ext, count, bytes) for every extension in the scope, largest count first."""
        where, args = [], []
        if folderId is not None:
            where.append("folderId = ?")
            args.append(folderId)
        if dirPrefix:
            clause, clauseArgs = self._dirClause(dirPrefix)
            where.append(clause)
            args.extend(clauseArgs)
        sql = (f"SELECT kind, ext, COUNT(*), COALESCE(SUM(size),0) FROM files WHERE {' AND '.join(where) or '1'} "
               "GROUP BY kind, ext ORDER BY COUNT(*) DESC, ext")
        with self.lock:
            return [tuple(r) for r in self.conn.execute(sql, args)]

    def getRows(self, ids: Sequence[int]) -> dict[int, FileRow]:
        out: dict[int, FileRow] = {}
        cols = ", ".join(FILE_COLUMNS)
        with self.lock:
            for part in chunked(list(ids)):
                for r in self.conn.execute(
                        f"SELECT {cols} FROM files WHERE id IN ({','.join('?' * len(part))})", tuple(part)):
                    out[r["id"]] = FileRow(*r)
        return out

    def getRow(self, fileId: int) -> FileRow | None:
        return self.getRows([fileId]).get(fileId)

    def setDimensions(self, fileId: int, width: int, height: int) -> None:
        with self.transaction() as cur:
            cur.execute("UPDATE files SET width=?, height=? WHERE id=?", (width, height, fileId))

    def setStatus(self, ids: Sequence[int], status: str) -> int:
        if status not in VALID_STATUSES:
            raise ValueError(status)
        changed = 0
        with self.transaction() as cur:
            for part in chunked(list(ids)):
                rows = cur.execute(
                    f"SELECT id, folderId, size, status, kind FROM files WHERE id IN ({','.join('?' * len(part))})",
                    tuple(part)).fetchall()
                perFolder: dict[int, dict[str, int]] = {}
                toChange = []
                for r in rows:
                    if r["status"] == status or r["kind"] not in MEDIA_KINDS:
                        continue
                    toChange.append(r["id"])
                    d = perFolder.setdefault(r["folderId"], {"queuedDelete": 0, "queuedDeleteBytes": 0})
                    if r["status"] == STATUS_DELETE:
                        d["queuedDelete"] -= 1
                        d["queuedDeleteBytes"] -= r["size"]
                    if status == STATUS_DELETE:
                        d["queuedDelete"] += 1
                        d["queuedDeleteBytes"] += r["size"]
                if toChange:
                    cur.execute(f"UPDATE files SET status=? WHERE id IN ({','.join('?' * len(toChange))})",
                                (status, *toChange))
                for folderId, d in perFolder.items():
                    self.applyDelta(cur, folderId, **d)
                changed += len(toChange)
        return changed

    def toggleStar(self, ids: Sequence[int]) -> None:
        rows = self.getRows(ids)
        if not rows:
            return
        newValue = 0 if all(r.starred for r in rows.values()) else 1
        with self.transaction() as cur:
            for part in chunked(list(rows)):
                cur.execute(f"UPDATE files SET starred=? WHERE id IN ({','.join('?' * len(part))})",
                            (newValue, *part))

    def deleteFileRow(self, cur: sqlite3.Cursor, row: FileRow) -> None:
        cur.execute("DELETE FROM files WHERE id=?", (row.id,))
        self.applyDelta(cur, row.folderId, **self.deltaForRow(row.kind, row.size, row.status, -1))

    def relocateFileRow(self, cur: sqlite3.Cursor, row: FileRow, newPath: str, newFolderId: int) -> None:
        """Point a row at its moved location inside another (or the same) watched folder."""
        self.applyDelta(cur, row.folderId, **self.deltaForRow(row.kind, row.size, row.status, -1))
        cur.execute(
            "UPDATE files SET path=?, dirPath=?, name=?, folderId=? WHERE id=?",
            (newPath, os.path.dirname(newPath), os.path.basename(newPath), newFolderId, row.id))
        self.applyDelta(cur, newFolderId, **self.deltaForRow(row.kind, row.size, row.status, +1))

    # ---------------------------------------------------------------- hashing
    def hashCandidates(self, folderIds: Sequence[int] | None = None) -> list[tuple]:
        """(id, path, size, mtime, partialHash, sha256, hashMtime) for media files sharing a size."""
        where = "kind IN ('photo','video') AND size > 0"
        args: list = []
        if folderIds:
            where += f" AND folderId IN ({','.join('?' * len(folderIds))})"
            args.extend(folderIds)
        sql = (f"SELECT id, path, size, mtime, partialHash, sha256, hashMtime FROM files WHERE {where} "
               f"AND size IN (SELECT size FROM files WHERE {where} GROUP BY size HAVING COUNT(*) > 1) "
               "ORDER BY size")
        with self.lock:
            return [tuple(r) for r in self.conn.execute(sql, args + args)]

    def storeHashes(self, items: Iterable[tuple[int, str | None, str | None, float]]) -> None:
        """items: (id, partialHash, sha256, hashMtime)."""
        with self.transaction() as cur:
            cur.executemany(
                "UPDATE files SET partialHash=COALESCE(?, partialHash), sha256=COALESCE(?, sha256), hashMtime=? "
                "WHERE id=?", [(p, s, m, i) for i, p, s, m in items])

    def storeDupGroups(self, groups: Sequence[Sequence[int]], folderIds: Sequence[int] | None = None) -> None:
        with self.transaction() as cur:
            if folderIds:
                cur.execute(f"UPDATE files SET dupGroup=NULL WHERE folderId IN ({','.join('?' * len(folderIds))})",
                            tuple(folderIds))
            else:
                cur.execute("UPDATE files SET dupGroup=NULL")
            start = cur.execute("SELECT COALESCE(MAX(dupGroup), 0) FROM files").fetchone()[0]
            for offset, group in enumerate(groups, start=1):
                for part in chunked(list(group)):
                    cur.execute(f"UPDATE files SET dupGroup=? WHERE id IN ({','.join('?' * len(part))})",
                                (start + offset, *part))

    def collapseSingletonGroups(self, cur: sqlite3.Cursor) -> None:
        cur.execute("UPDATE files SET dupGroup=NULL WHERE dupGroup IN "
                    "(SELECT dupGroup FROM files WHERE dupGroup IS NOT NULL GROUP BY dupGroup HAVING COUNT(*) < 2)")

    # ------------------------------------------------------------------ audit
    def addAudit(self, cur: sqlite3.Cursor, action: str, srcPath: str, dstPath: str | None,
                 size: int | None, sha256: str | None, result: str) -> None:
        cur.execute("INSERT INTO auditLog(ts, action, srcPath, dstPath, size, sha256, result) VALUES (?,?,?,?,?,?,?)",
                    (time.time(), action, srcPath, dstPath, size, sha256, result))


class _Transaction:
    def __init__(self, db: PhotoDB):
        self.db = db
        self.cur: sqlite3.Cursor | None = None

    def __enter__(self) -> sqlite3.Cursor:
        self.db.lock.acquire()
        self.cur = self.db.conn.cursor()
        self.cur.execute("BEGIN IMMEDIATE")
        return self.cur

    def __exit__(self, excType, exc, tb) -> bool:
        try:
            if excType is None:
                self.cur.execute("COMMIT")
            else:
                self.cur.execute("ROLLBACK")
        finally:
            self.cur.close()
            self.db.lock.release()
        return False
