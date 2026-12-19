"""Thumbnail generation, on-disk thumb cache and an in-memory byte-budget LRU.

generateThumb() is a plain module-level function so it can run inside a
ProcessPoolExecutor (true multi-core decoding on many-core CPUs). It only
imports Pillow, keeping worker processes light.

Videos get exactly one poster frame, extracted with ffmpeg (duration probed
with ffprobe) when those tools are on PATH; otherwise the UI shows a
placeholder tile.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import subprocess
import sys
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable

THUMB_SIZE = 320
THUMB_QUALITY = 82
PIXMAP_CACHE_MIN = 512 * 1024 * 1024
PIXMAP_CACHE_MAX = 1024 * 1024 * 1024
PIXMAP_CACHE_DEFAULT = 768 * 1024 * 1024
PREFETCH_PAUSE_RSS = int(1.5 * 1024 * 1024 * 1024)
FFMPEG_TIMEOUT_S = 20
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def thumbsDir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / ".config")
    path = Path(base) / "PhotoPulse" / "thumbs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def thumbKey(path: str, size: int, mtime: float) -> str:
    raw = f"{os.path.normcase(path)}|{size}|{int(mtime)}".encode("utf-8", "surrogatepass")
    return hashlib.sha1(raw).hexdigest()


def thumbPathFor(path: str, size: int, mtime: float, root: Path | None = None) -> Path:
    key = thumbKey(path, size, mtime)
    return (root or thumbsDir()) / key[:2] / f"{key}.jpg"


def findTool(name: str) -> str | None:
    return shutil.which(name) or shutil.which(f"{name}.exe")


def probeDuration(videoPath: str) -> float | None:
    ffprobe = findTool("ffprobe")
    if not ffprobe:
        return None
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", videoPath],
            capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_S, creationflags=CREATE_NO_WINDOW)
        return float(out.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def extractPosterFrame(videoPath: str, outPath: Path, edge: int = THUMB_SIZE) -> bool:
    """Write a single poster frame (≈10% into the clip) as JPEG. Returns False if ffmpeg is unavailable/fails."""
    ffmpeg = findTool("ffmpeg")
    if not ffmpeg:
        return False
    duration = probeDuration(videoPath)
    seek = max(0.0, min(duration * 0.1, 30.0)) if duration else 1.0
    outPath.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg, "-v", "error", "-y", "-ss", f"{seek:.2f}", "-i", videoPath, "-frames:v", "1",
           "-vf", f"scale='min({edge},iw)':-2", "-q:v", "4", str(outPath)]
    try:
        subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT_S, creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return False
    return outPath.exists() and outPath.stat().st_size > 0


def generateThumb(path: str, kind: str, size: int, mtime: float, root: str | None = None,
                  edge: int = THUMB_SIZE) -> tuple[str | None, int, int]:
    """Create (or reuse) the disk thumbnail. Returns (thumbPath | None, srcWidth, srcHeight)."""
    out = thumbPathFor(path, size, mtime, Path(root) if root else None)
    if kind == "video":
        if out.exists() or extractPosterFrame(path, out, edge):
            return str(out), 0, 0
        return None, 0, 0
    from PIL import Image, ImageOps

    try:
        with Image.open(path) as img:
            srcW, srcH = img.size
            if out.exists():
                return str(out), srcW, srcH
            img.draft("RGB", (edge * 2, edge * 2))  # JPEG DCT downscale: big speedup for camera files
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGBA")
                background = Image.new("RGB", img.size, (24, 27, 33))
                background.paste(img, mask=img.split()[-1])
                img = background
            img.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix(".tmp")
            img.save(tmp, "JPEG", quality=THUMB_QUALITY, optimize=False)
            os.replace(tmp, out)
            return str(out), srcW, srcH
    except Exception:  # noqa: BLE001 - corrupt/unsupported images must never crash a worker
        return None, 0, 0


def getRssBytes() -> int:
    """Resident set size of this process (Windows: WorkingSetSize)."""
    if sys.platform == "win32":
        class ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p  # pseudo-handle (-1) must not be truncated to int
        getInfo = kernel32.K32GetProcessMemoryInfo
        getInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(ProcessMemoryCounters), ctypes.c_ulong]
        getInfo.restype = ctypes.c_int
        if getInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return int(counters.WorkingSetSize)
        return 0
    try:
        with open("/proc/self/statm") as fh:
            return int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError):
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024


def shouldPausePrefetch(limit: int = PREFETCH_PAUSE_RSS) -> bool:
    return getRssBytes() > limit


def clampCacheBudget(budget: int) -> int:
    return max(PIXMAP_CACHE_MIN, min(PIXMAP_CACHE_MAX, budget))


class ByteLRU:
    """LRU keyed cache bounded by total cost in bytes (used for decoded QPixmaps)."""

    def __init__(self, budget: int = PIXMAP_CACHE_DEFAULT, costFn: Callable[[Any], int] | None = None):
        self.budget = budget
        self.costFn = costFn or (lambda value: 1)
        self.items: OrderedDict[Any, tuple[Any, int]] = OrderedDict()
        self.used = 0

    def __len__(self) -> int:
        return len(self.items)

    def __contains__(self, key) -> bool:
        return key in self.items

    def get(self, key, default=None):
        item = self.items.get(key)
        if item is None:
            return default
        self.items.move_to_end(key)
        return item[0]

    def put(self, key, value) -> None:
        cost = int(self.costFn(value))
        if key in self.items:
            self.used -= self.items.pop(key)[1]
        if cost > self.budget:
            return
        self.items[key] = (value, cost)
        self.used += cost
        while self.used > self.budget and self.items:
            _, (_, oldCost) = self.items.popitem(last=False)
            self.used -= oldCost

    def discard(self, key) -> None:
        item = self.items.pop(key, None)
        if item is not None:
            self.used -= item[1]

    def clear(self) -> None:
        self.items.clear()
        self.used = 0
