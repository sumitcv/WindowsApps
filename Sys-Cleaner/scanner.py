from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable


# Directories that should never be scanned for deletion or have files auto-flagged
PROTECTED_DIR_PREFIXES = (
    r"c:\windows\system32",
    r"c:\windows\syswow64",
    r"c:\windows\winsxs",
    r"c:\windows\servicing",
    r"c:\windows\boot",
    r"c:\windows\fonts",
    r"c:\program files",
    r"c:\program files (x86)",
    r"c:\programdata\microsoft\windows defender",
    r"c:\$recycle.bin",
    r"c:\system volume information",
    r"c:\recovery",
)

TEMP_EXTENSIONS = {".tmp", ".temp", ".bak", ".old", ".chk", ".gid", ".~"}
LOG_EXTENSIONS = {".log", ".dmp", ".mdmp", ".hdmp", ".wer", ".etl"}
INSTALLER_EXTENSIONS = {".msi", ".msp", ".msu", ".cab"}
CACHE_DIR_NAMES = {
    "temp",
    "tmp",
    "cache",
    "caches",
    "code cache",
    "gpucache",
    "shadercache",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "crashdumps",
    "wer",
}
JUNK_FILE_NAMES = {"thumbs.db", "ehthumbs.db", ".ds_store"}

DEFAULT_LARGE_FILE_BYTES = 100 * 1024 * 1024  # 100 MB


@dataclass(slots=True)
class ScanItem:
    path: str
    name: str
    category: str
    size_bytes: int
    modified_ts: float
    reason: str
    safety: str = "Review"
    safety_hint: str = "Review before deleting"

    @property
    def modified_str(self) -> str:
        return datetime.fromtimestamp(self.modified_ts).strftime("%Y-%m-%d %H:%M")

    @property
    def size_str(self) -> str:
        return format_size(self.size_bytes)


@dataclass(slots=True)
class ScanStats:
    scanned_files: int = 0
    scanned_dirs: int = 0
    skipped_errors: int = 0
    flagged_count: int = 0
    flagged_bytes: int = 0
    elapsed_sec: float = 0.0
    current_path: str = ""


def format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    units = ("KB", "MB", "GB", "TB")
    value = float(num_bytes)
    for unit in units:
        value /= 1024.0
        if value < 1024.0 or unit == units[-1]:
            return f"{value:.2f} {unit}"
    return f"{num_bytes} B"


def is_protected_path(path: str) -> bool:
    norm = os.path.normpath(path).lower()
    for prefix in PROTECTED_DIR_PREFIXES:
        if norm == prefix or norm.startswith(prefix + os.sep):
            return True
    return False


def classify_file(
    file_path: str,
    file_name: str,
    size_bytes: int,
    large_file_threshold: int = DEFAULT_LARGE_FILE_BYTES,
    rel_path: str | None = None,
) -> tuple[str, str, str, str] | None:
    """Return (category, reason, safety, safety_hint) if the file looks unnecessary, else None."""
    lower_name = file_name.lower()
    _, ext = os.path.splitext(lower_name)
    check_path = (rel_path if rel_path is not None else file_path).lower()
    path_parts = set(os.path.dirname(check_path).split(os.sep))

    if is_protected_path(file_path):
        return (
            "Protected",
            "Inside a protected Windows/system directory",
            "Caution",
            "Do not delete — critical system path",
        )

    if lower_name in JUNK_FILE_NAMES:
        return (
            "Temp & Cache",
            f"System thumbnail/metadata file ({file_name})",
            "Safe",
            "Safe to delete — Windows regenerates this automatically",
        )

    if ext in TEMP_EXTENSIONS:
        return (
            "Temp & Cache",
            f"Temporary/backup extension ({ext})",
            "Safe",
            "Safe to delete — temporary or old backup file",
        )

    if ext in LOG_EXTENSIONS:
        return (
            "Logs & Dumps",
            f"Log or crash dump file ({ext})",
            "Safe",
            "Safe to delete — diagnostic log/crash dump",
        )

    if path_parts & CACHE_DIR_NAMES:
        return (
            "Temp & Cache",
            "Inside a temp or cache directory",
            "Safe",
            "Safe to delete — app/system cache regenerates if needed",
        )

    if ext in INSTALLER_EXTENSIONS and (
        "downloads" in path_parts or "temp" in path_parts or "softwaredistribution" in path_parts
    ):
        return (
            "Installers",
            f"Installer package ({ext}) in Downloads/Temp",
            "Review",
            "Review first — safe if software is already installed",
        )

    if size_bytes >= large_file_threshold:
        return (
            "Large Files",
            f"Large file (>= {format_size(large_file_threshold)})",
            "Review",
            "Review first — may be personal video, ISO, or archive",
        )

    return None


class DriveScanner:
    """Scans a drive or directory for unnecessary files with cancellation support."""

    def __init__(
        self,
        root_path: str = "C:\\",
        large_file_mb: int = 100,
        include_protected: bool = False,
    ) -> None:
        self.root_path = root_path
        self.large_file_bytes = max(1, large_file_mb) * 1024 * 1024
        self.include_protected = include_protected

    def scan(
        self,
        cancel_event: threading.Event,
        on_item: Callable[[ScanItem], None] | None = None,
        on_progress: Callable[[ScanStats], None] | None = None,
    ) -> tuple[list[ScanItem], ScanStats]:
        start_time = time.monotonic()
        stats = ScanStats()
        results: list[ScanItem] = []
        last_report = start_time

        abs_root = os.path.abspath(self.root_path)
        stack = [abs_root]
        while stack:
            if cancel_event.is_set():
                break

            current_dir = stack.pop()
            if not self.include_protected and is_protected_path(current_dir):
                continue

            stats.scanned_dirs += 1
            stats.current_path = current_dir

            try:
                with os.scandir(current_dir) as it:
                    for entry in it:
                        if cancel_event.is_set():
                            break
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                if self.include_protected or not is_protected_path(entry.path):
                                    stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                stats.scanned_files += 1
                                stat_res = entry.stat(follow_symlinks=False)
                                classification = classify_file(
                                    entry.path,
                                    entry.name,
                                    stat_res.st_size,
                                    self.large_file_bytes,
                                    rel_path=os.path.relpath(entry.path, abs_root),
                                )
                                if classification is not None:
                                    category, reason, safety, safety_hint = classification
                                    item = ScanItem(
                                        path=entry.path,
                                        name=entry.name,
                                        category=category,
                                        size_bytes=stat_res.st_size,
                                        modified_ts=stat_res.st_mtime,
                                        reason=reason,
                                        safety=safety,
                                        safety_hint=safety_hint,
                                    )
                                    results.append(item)
                                    stats.flagged_count += 1
                                    stats.flagged_bytes += stat_res.st_size
                                    if on_item is not None:
                                        on_item(item)
                        except (OSError, PermissionError):
                            stats.skipped_errors += 1
            except (OSError, PermissionError):
                stats.skipped_errors += 1

            now = time.monotonic()
            if on_progress is not None and (now - last_report) >= 0.15:
                stats.elapsed_sec = now - start_time
                on_progress(stats)
                last_report = now

        stats.elapsed_sec = time.monotonic() - start_time
        if on_progress is not None:
            on_progress(stats)
        return results, stats


# --- Windows Recycle Bin & Safe Deletion ---

class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", wintypes.WORD),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", wintypes.LPVOID),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


_FO_DELETE = 3
_FOF_SILENT = 0x0004
_FOF_NOCONFIRMATION = 0x0010
_FOF_ALLOWUNDO = 0x0040
_FOF_NOERRORUI = 0x0400


def send_to_recycle_bin(paths: Iterable[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """Move files to the Windows Recycle Bin. Returns (deleted_paths, errors)."""
    deleted: list[str] = []
    errors: list[tuple[str, str]] = []

    shell32 = ctypes.windll.shell32
    for path in paths:
        if is_protected_path(path):
            errors.append((path, "Protected system path"))
            continue
        if not os.path.exists(path):
            errors.append((path, "File no longer exists"))
            continue

        # Double-null terminated string required by SHFileOperationW
        p_from = os.path.abspath(path) + "\0\0"
        op = _SHFILEOPSTRUCTW(
            hwnd=None,
            wFunc=_FO_DELETE,
            pFrom=p_from,
            pTo=None,
            fFlags=_FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_NOERRORUI | _FOF_SILENT,
            fAnyOperationsAborted=False,
            hNameMappings=None,
            lpszProgressTitle=None,
        )
        res = shell32.SHFileOperationW(ctypes.byref(op))
        if res == 0 and not op.fAnyOperationsAborted:
            deleted.append(path)
        else:
            errors.append((path, f"Recycle Bin operation failed (code {res})"))

    return deleted, errors


def delete_permanently(paths: Iterable[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """Permanently delete files. Returns (deleted_paths, errors)."""
    deleted: list[str] = []
    errors: list[tuple[str, str]] = []

    for path in paths:
        if is_protected_path(path):
            errors.append((path, "Protected system path"))
            continue
        try:
            Path(path).unlink()
            deleted.append(path)
        except OSError as exc:
            errors.append((path, str(exc)))

    return deleted, errors
