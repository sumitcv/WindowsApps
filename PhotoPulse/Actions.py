"""File-system actions: triage status, move to target bucket, purge to Recycle Bin.

Every action updates SQLite and the folder counters in the same transaction
(O(1) deltas), and every Move / Purge writes an audit trail: rows in the
auditLog table plus a CSV and a JSON file per session under
%APPDATA%\\PhotoPulse\\audit.
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Sequence

from DB import STATUS_DELETE, FileRow, PhotoDB, appDataDir

TrashFn = Callable[[str], None]


def defaultTrash(path: str) -> None:
    from send2trash import send2trash
    send2trash(path)


def auditDir() -> Path:
    path = appDataDir() / "audit"
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass
class ActionResult:
    action: str
    okCount: int = 0
    okBytes: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    records: list[dict] = field(default_factory=list)
    csvPath: str | None = None
    jsonPath: str | None = None


def uniqueDestination(targetDir: str, name: str) -> str:
    """target/name, or target/name (2).ext, (3)... if it already exists."""
    candidate = os.path.join(targetDir, name)
    if not os.path.exists(candidate):
        return candidate
    stem, ext = os.path.splitext(name)
    counter = 2
    while True:
        candidate = os.path.join(targetDir, f"{stem} ({counter}){ext}")
        if not os.path.exists(candidate):
            return candidate
        counter += 1


def writeAuditFiles(result: ActionResult, directory: Path | None = None) -> None:
    if not result.records:
        return
    directory = directory or auditDir()
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    base = directory / f"{result.action}_{stamp}"
    csvPath, jsonPath = base.with_suffix(".csv"), base.with_suffix(".json")
    fields = ["timestamp", "action", "result", "srcPath", "dstPath", "size", "sha256", "error"]
    with open(csvPath, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for rec in result.records:
            writer.writerow({k: rec.get(k, "") for k in fields})
    summary = {
        "action": result.action, "okCount": result.okCount, "okBytes": result.okBytes,
        "failedCount": len(result.failed), "records": result.records,
    }
    with open(jsonPath, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)
    result.csvPath, result.jsonPath = str(csvPath), str(jsonPath)


def setStatus(db: PhotoDB, ids: Sequence[int], status: str) -> int:
    return db.setStatus(ids, status)


def toggleStar(db: PhotoDB, ids: Sequence[int]) -> None:
    db.toggleStar(ids)


def purgeFiles(db: PhotoDB, ids: Sequence[int], trash: TrashFn = defaultTrash,
               auditDirectory: Path | None = None, onlyQueued: bool = True,
               progress: Callable[[int, int], None] | None = None) -> ActionResult:
    """Send files to the Recycle Bin (never a hard delete) and remove their rows.

    With onlyQueued=True (the default used by the UI) only rows whose status is
    'delete' are purged, so a stale selection can never purge unreviewed files.
    """
    result = ActionResult("purge")
    rows = db.getRows(ids)
    ordered = [rows[i] for i in ids if i in rows]
    for index, row in enumerate(ordered, start=1):
        if onlyQueued and row.status != STATUS_DELETE:
            continue
        record = {"timestamp": datetime.now().isoformat(timespec="seconds"), "action": "purge",
                  "srcPath": row.path, "dstPath": "RecycleBin", "size": row.size, "sha256": row.sha256 or ""}
        try:
            if os.path.exists(row.path):
                trash(row.path)
            elif not os.path.isdir(os.path.dirname(row.path)):
                raise OSError("source folder or drive is offline")
            outcome = "ok"
            with db.transaction() as cur:
                db.deleteFileRow(cur, row)
                db.addAudit(cur, "purge", row.path, "RecycleBin", row.size, row.sha256, outcome)
            result.okCount += 1
            result.okBytes += row.size
        except Exception as exc:  # noqa: BLE001 - report every failure, keep going
            outcome = "failed"
            record["error"] = str(exc)
            result.failed.append((row.path, str(exc)))
            with db.transaction() as cur:
                db.addAudit(cur, "purge", row.path, "RecycleBin", row.size, row.sha256, f"failed: {exc}")
        record["result"] = outcome
        result.records.append(record)
        if progress:
            progress(index, len(ordered))
    with db.transaction() as cur:
        db.collapseSingletonGroups(cur)
    writeAuditFiles(result, auditDirectory)
    return result


def moveFiles(db: PhotoDB, ids: Sequence[int], targetDir: str, auditDirectory: Path | None = None,
              progress: Callable[[int, int], None] | None = None) -> ActionResult:
    """Move files into a target bucket (any drive). Cross-drive moves copy + delete via shutil.move.

    If the destination lies inside a watched folder the row is relocated
    there (counters move with it); otherwise the row leaves the library.
    """
    result = ActionResult("move")
    os.makedirs(targetDir, exist_ok=True)
    destFolder = db.folderForPath(targetDir)
    rows = db.getRows(ids)
    ordered = [rows[i] for i in ids if i in rows]
    for index, row in enumerate(ordered, start=1):
        record = {"timestamp": datetime.now().isoformat(timespec="seconds"), "action": "move",
                  "srcPath": row.path, "size": row.size, "sha256": row.sha256 or ""}
        try:
            if os.path.normcase(os.path.dirname(row.path)) == os.path.normcase(os.path.normpath(targetDir)):
                raise ValueError("already in target folder")
            dest = uniqueDestination(targetDir, row.name)
            shutil.move(row.path, dest)
            record["dstPath"] = dest
            with db.transaction() as cur:
                if destFolder is not None:
                    db.relocateFileRow(cur, row, dest, destFolder.id)
                else:
                    db.deleteFileRow(cur, row)
                db.addAudit(cur, "move", row.path, dest, row.size, row.sha256, "ok")
            record["result"] = "ok"
            result.okCount += 1
            result.okBytes += row.size
        except Exception as exc:  # noqa: BLE001
            record["result"] = "failed"
            record["error"] = str(exc)
            result.failed.append((row.path, str(exc)))
            with db.transaction() as cur:
                db.addAudit(cur, "move", row.path, record.get("dstPath"), row.size, row.sha256, f"failed: {exc}")
        result.records.append(record)
        if progress:
            progress(index, len(ordered))
    with db.transaction() as cur:
        db.collapseSingletonGroups(cur)
    writeAuditFiles(result, auditDirectory)
    return result


def addFiles(db: PhotoDB, folderId: int, paths: Sequence[str]) -> int:
    """Register newly added files (e.g. copied in by the user) and bump counters."""
    from Scanner import classify

    entries = []
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            continue
        ext, kind = classify(os.path.basename(path))
        entries.append((os.path.normpath(path), os.path.dirname(os.path.normpath(path)),
                        os.path.basename(path), ext, kind, st.st_size, st.st_mtime))
    inserted, _ = db.upsertScanBatch(folderId, entries)
    return inserted


def openInExplorer(path: str) -> None:
    """Reveal a file (or open a folder) in Windows Explorer."""
    if sys.platform == "win32":
        if os.path.isdir(path):
            subprocess.Popen(["explorer", os.path.normpath(path)])
        else:
            subprocess.Popen(f'explorer /select,"{os.path.normpath(path)}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path) if os.path.isfile(path) else path])


def openWithDefaultApp(path: str) -> None:
    if sys.platform == "win32":
        os.startfile(path)  # noqa: S606 - user-initiated open of their own file
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def formatBytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:,.0f} {unit}" if unit == "B" else f"{value:,.2f} {unit}"
        value /= 1024
    return f"{size} B"


def formatExactBytes(size: int) -> str:
    return f"{size:,} B"


def formatTime(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else ""


def summarize(rows: Sequence[FileRow]) -> tuple[int, int]:
    return len(rows), sum(r.size for r in rows)
