"""Thumbnail generation, on-disk thumb cache, persistent thumb index and an in-memory byte-budget LRU.

Photos: generateThumb() is a plain module-level function so it runs inside a
ProcessPoolExecutor (true multi-core decoding). It only imports Pillow.

Videos: generateVideoThumb() runs on a small bounded thread pool and tries,
in order:
  1. the disk thumb we already made (keyed by path + size + mtime),
  2. the Windows shell thumbnail cache (IShellItemImageFactory, cache-only:
     no decoding, typically < 5 ms),
  3. ffmpeg: input seek (-ss before -i), keyframe-only decode, scaled to
     320 px, exactly one frame, hard per-file timeout,
  4. when ffmpeg is not installed, a full Windows shell extraction.
Every outcome (including corrupt / timed-out files) is recorded in
ThumbIndex so unchanged videos are never extracted twice.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

THUMB_SIZE = 320
THUMB_QUALITY = 82
PIXMAP_CACHE_MIN = 512 * 1024 * 1024
PIXMAP_CACHE_MAX = 1024 * 1024 * 1024
PIXMAP_CACHE_DEFAULT = 768 * 1024 * 1024
PREFETCH_PAUSE_RSS = int(1.5 * 1024 * 1024 * 1024)
VIDEO_TIMEOUT_S = 8          # strict per-file ffmpeg budget; a stuck file can never hold a slot longer
VIDEO_CONCURRENCY = max(2, min(6, (os.cpu_count() or 4) // 4))  # disk-bound: more parallel HDD seeks only thrash
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

STATE_OK = "ok"
STATE_FAILED = "failed"      # corrupt / unreadable / no video stream
STATE_TIMEOUT = "timeout"
STATE_NO_TOOL = "noTool"     # nothing could produce a frame on this machine
SOURCE_DISK, SOURCE_SHELL_CACHE, SOURCE_FFMPEG, SOURCE_SHELL = "disk", "shellCache", "ffmpeg", "shell"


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


# ------------------------------------------------------------ Windows shell
SIIGBF_BIGGERSIZEOK = 0x1
SIIGBF_THUMBNAILONLY = 0x8
SIIGBF_INCACHEONLY = 0x10
_comState = threading.local()


class _Guid(ctypes.Structure):
    _fields_ = [("data1", ctypes.c_uint32), ("data2", ctypes.c_uint16), ("data3", ctypes.c_uint16),
                ("data4", ctypes.c_ubyte * 8)]

    def __init__(self, text: str):
        super().__init__()
        import uuid
        raw = uuid.UUID(text).bytes_le
        ctypes.memmove(ctypes.byref(self), raw, 16)


class _Size(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]


class _Bitmap(ctypes.Structure):
    _fields_ = [("bmType", ctypes.c_long), ("bmWidth", ctypes.c_long), ("bmHeight", ctypes.c_long),
                ("bmWidthBytes", ctypes.c_long), ("bmPlanes", ctypes.c_ushort), ("bmBitsPixel", ctypes.c_ushort),
                ("bmBits", ctypes.c_void_p)]


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", ctypes.c_ushort), ("biBitCount", ctypes.c_ushort), ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", ctypes.c_uint32), ("biClrImportant", ctypes.c_uint32)]


IID_SHELL_ITEM_IMAGE_FACTORY = "bcc18b79-ba16-442f-80c4-8a59c30c463b"


def _ensureCom() -> bool:
    if getattr(_comState, "ready", False):
        return True
    ole32 = ctypes.WinDLL("ole32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole32.CoInitializeEx.restype = ctypes.c_long
    hr = ole32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED: worker threads never pump messages
    _comState.ready = hr in (0, 1)        # S_OK / S_FALSE (already initialised)
    return _comState.ready


def _hbitmapToImage(hbitmap: int):
    """Copy a 32-bit HBITMAP into a Pillow RGB image (top-down)."""
    from PIL import Image

    gdi32 = ctypes.WinDLL("gdi32")
    user32 = ctypes.WinDLL("user32")
    gdi32.GetObjectW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    gdi32.GetDIBits.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p,
                                ctypes.c_void_p, ctypes.c_uint]
    user32.GetDC.argtypes = [ctypes.c_void_p]
    user32.GetDC.restype = ctypes.c_void_p
    user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    bmp = _Bitmap()
    if not gdi32.GetObjectW(hbitmap, ctypes.sizeof(bmp), ctypes.byref(bmp)) or bmp.bmWidth <= 0:
        return None
    width, height = bmp.bmWidth, abs(bmp.bmHeight)
    header = _BitmapInfoHeader(ctypes.sizeof(_BitmapInfoHeader), width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
    buffer = ctypes.create_string_buffer(width * height * 4)
    hdc = user32.GetDC(None)
    try:
        lines = gdi32.GetDIBits(hdc, hbitmap, 0, height, buffer, ctypes.byref(header), 0)
    finally:
        user32.ReleaseDC(None, hdc)
    if lines != height:
        return None
    return Image.frombuffer("RGB", (width, height), buffer.raw, "raw", "BGRX", 0, 1)


def shellThumbnail(path: str, edge: int = THUMB_SIZE, cacheOnly: bool = True):
    """Thumbnail from the Windows shell (Explorer's thumbcache). Returns a Pillow image or None.

    cacheOnly=True never decodes anything: it is a lookup in thumbcache_*.db,
    so it is safe to call for every tile. cacheOnly=False lets Windows extract
    the frame itself (used only when ffmpeg is unavailable).
    """
    if sys.platform != "win32" or not _ensureCom():
        return None
    shell32 = ctypes.WinDLL("shell32")
    gdi32 = ctypes.WinDLL("gdi32")
    shell32.SHCreateItemFromParsingName.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.POINTER(_Guid),
                                                    ctypes.POINTER(ctypes.c_void_p)]
    shell32.SHCreateItemFromParsingName.restype = ctypes.c_long
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    factory = ctypes.c_void_p()
    iid = _Guid(IID_SHELL_ITEM_IMAGE_FACTORY)
    if shell32.SHCreateItemFromParsingName(os.path.abspath(path), None, ctypes.byref(iid), ctypes.byref(factory)) != 0 \
            or not factory:
        return None
    vtable = ctypes.cast(factory, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    getImage = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, _Size, ctypes.c_uint32,
                                  ctypes.POINTER(ctypes.c_void_p))(vtable[3])
    release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
    hbitmap = ctypes.c_void_p()
    try:
        flags = SIIGBF_THUMBNAILONLY | SIIGBF_BIGGERSIZEOK | (SIIGBF_INCACHEONLY if cacheOnly else 0)
        if getImage(factory, _Size(edge, edge), flags, ctypes.byref(hbitmap)) != 0 or not hbitmap:
            return None
        try:
            return _hbitmapToImage(hbitmap.value)
        finally:
            gdi32.DeleteObject(hbitmap)
    except OSError:
        return None
    finally:
        release(factory)


def saveThumbImage(image, out: Path, edge: int = THUMB_SIZE) -> str:
    from PIL import Image

    image.thumbnail((edge, edge), Image.Resampling.BILINEAR)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.stem + f".{threading.get_ident()}.tmp")
    image.save(tmp, "JPEG", quality=THUMB_QUALITY)
    os.replace(tmp, out)
    return str(out)


# ------------------------------------------------------------------ ffmpeg
def ffmpegPosterFrame(videoPath: str, outPath: Path, seek: float, edge: int = THUMB_SIZE,
                      timeout: float = VIDEO_TIMEOUT_S) -> tuple[str, str]:
    """One keyframe near *seek*, scaled to edge px. Returns (state, error)."""
    ffmpeg = findTool("ffmpeg")
    if not ffmpeg:
        return STATE_NO_TOOL, "ffmpeg not found"
    outPath.parent.mkdir(parents=True, exist_ok=True)
    tmp = outPath.with_name(outPath.stem + f".{threading.get_ident()}.ff.jpg")
    scale = f"scale=w={edge}:h={edge}:force_original_aspect_ratio=decrease:flags=fast_bilinear"
    for attempt in (seek, 0.0) if seek > 0 else (0.0,):
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-threads", "1",
               "-skip_frame", "nokey",                 # decode keyframes only
               "-ss", f"{attempt:.2f}", "-i", videoPath,  # input seek: jumps straight to the keyframe
               "-map", "0:v:0", "-an", "-sn", "-dn", "-frames:v", "1", "-vf", scale,
               "-q:v", "5", "-f", "image2", "-y", str(tmp)]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            tmp.unlink(missing_ok=True)
            return STATE_TIMEOUT, f"ffmpeg exceeded {timeout:.0f}s"
        except OSError as exc:
            return STATE_FAILED, str(exc)
        if tmp.exists() and tmp.stat().st_size > 0:
            os.replace(tmp, outPath)
            return STATE_OK, ""
        error = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no frame decoded"]
    tmp.unlink(missing_ok=True)
    return STATE_FAILED, error[0][:300]


@dataclass
class VideoThumbResult:
    thumbPath: str | None
    state: str
    source: str
    durationS: float | None
    error: str = ""


def generateVideoThumb(path: str, size: int, mtime: float, root: str | None = None, edge: int = THUMB_SIZE,
                       timeout: float = VIDEO_TIMEOUT_S, durationS: float | None = None) -> VideoThumbResult:
    """Poster frame for one video: disk -> shell cache -> ffmpeg -> shell extraction. Never raises."""
    from Scanner import readVideoDuration

    out = thumbPathFor(path, size, mtime, Path(root) if root else None)
    if durationS is None:
        durationS = readVideoDuration(path)
    if out.exists():
        return VideoThumbResult(str(out), STATE_OK, SOURCE_DISK, durationS)
    if not os.path.exists(path):
        return VideoThumbResult(None, STATE_FAILED, "", durationS, "file not reachable")
    try:
        image = shellThumbnail(path, edge, cacheOnly=True)
        if image is not None:
            return VideoThumbResult(saveThumbImage(image, out, edge), STATE_OK, SOURCE_SHELL_CACHE, durationS)
        seek = min(durationS * 0.1, 30.0) if durationS else 1.0
        state, error = ffmpegPosterFrame(path, out, seek, edge, timeout)
        if state == STATE_OK:
            return VideoThumbResult(str(out), STATE_OK, SOURCE_FFMPEG, durationS)
        if state == STATE_NO_TOOL:
            image = shellThumbnail(path, edge, cacheOnly=False)
            if image is not None:
                return VideoThumbResult(saveThumbImage(image, out, edge), STATE_OK, SOURCE_SHELL, durationS)
            return VideoThumbResult(None, STATE_FAILED if sys.platform == "win32" else STATE_NO_TOOL, "",
                                    durationS, "no thumbnail provider produced a frame")
        return VideoThumbResult(None, state, SOURCE_FFMPEG, durationS, error)
    except Exception as exc:  # noqa: BLE001 - one bad file must never stall the queue
        return VideoThumbResult(None, STATE_FAILED, "", durationS, str(exc)[:300])


# -------------------------------------------------------------- thumb index
class ThumbIndex:
    """Persistent (path, size, mtime) -> thumb hash / state / duration map in thumbs\\index.db.

    Lets the UI skip videos already extracted *or* already known to be
    corrupt, and show durations instantly on the next launch. Entries are
    valid only while size and mtime match, so edited files are redone.
    """

    def __init__(self, root: Path | None = None):
        self.root = root or thumbsDir()
        self.conn = sqlite3.connect(str(self.root / "index.db"), timeout=10, isolation_level=None,
                                    check_same_thread=False)
        self.lock = threading.Lock()
        self.memo: OrderedDict[str, tuple | None] = OrderedDict()
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS thumbIndex (pathKey TEXT PRIMARY KEY, size INTEGER NOT NULL, "
                "mtime REAL NOT NULL, thumbHash TEXT, state TEXT NOT NULL, source TEXT, durationS REAL, "
                "error TEXT, updatedAt REAL NOT NULL)")

    @staticmethod
    def pathKey(path: str) -> str:
        return os.path.normcase(os.path.normpath(path))

    def get(self, path: str, size: int, mtime: float) -> dict | None:
        key = self.pathKey(path)
        with self.lock:
            if key in self.memo:
                row = self.memo[key]
                self.memo.move_to_end(key)
            else:
                row = self.conn.execute(
                    "SELECT size, mtime, thumbHash, state, source, durationS, error FROM thumbIndex WHERE pathKey=?",
                    (key,)).fetchone()
                self.memo[key] = row
                if len(self.memo) > 200_000:
                    self.memo.popitem(last=False)
        if row is None or row[0] != size or abs(row[1] - mtime) > 1e-3:
            return None
        return {"thumbHash": row[2], "state": row[3], "source": row[4], "durationS": row[5], "error": row[6]}

    def put(self, path: str, size: int, mtime: float, result: VideoThumbResult) -> None:
        key = self.pathKey(path)
        thumbHash = thumbKey(path, size, mtime) if result.state == STATE_OK else None
        row = (size, mtime, thumbHash, result.state, result.source, result.durationS, result.error)
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO thumbIndex(pathKey, size, mtime, thumbHash, state, source, durationS, error, "
                "updatedAt) VALUES (?,?,?,?,?,?,?,?,?)", (key, *row, time.time()))
            self.memo[key] = row

    def thumbFile(self, entry: dict) -> Path | None:
        if not entry or not entry.get("thumbHash"):
            return None
        return self.root / entry["thumbHash"][:2] / f"{entry['thumbHash']}.jpg"

    def close(self) -> None:
        with self.lock:
            self.conn.close()


def generateThumb(path: str, kind: str, size: int, mtime: float, root: str | None = None,
                  edge: int = THUMB_SIZE) -> tuple[str | None, int, int]:
    """Create (or reuse) the disk thumbnail. Returns (thumbPath | None, srcWidth, srcHeight)."""
    out = thumbPathFor(path, size, mtime, Path(root) if root else None)
    if kind == "video":
        result = generateVideoThumb(path, size, mtime, root, edge)
        return result.thumbPath, 0, 0
    from PIL import Image, ImageOps

    heif = os.path.splitext(path)[1].lower() in HEIF_EXTS
    if heif and not registerHeif():
        return heifFallbackThumb(path, out, edge)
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
        return heifFallbackThumb(path, out, edge) if heif else (None, 0, 0)


HEIF_EXTS = frozenset({".heic", ".heif", ".avif"})


def registerHeif() -> bool:
    """Teach Pillow to open HEIC/HEIF/AVIF (pillow-heif). False when the package is missing."""
    try:
        import pillow_heif
    except ImportError:
        return False
    pillow_heif.register_heif_opener()
    return True


def heifFallbackThumb(path: str, out: Path, edge: int = THUMB_SIZE) -> tuple[str | None, int, int]:
    """HEIC without pillow-heif (or a file it rejects): Windows shell (HEIF extension) first, then ffmpeg."""
    if out.exists():
        return str(out), 0, 0
    image = shellThumbnail(path, edge, cacheOnly=True) or shellThumbnail(path, edge, cacheOnly=False)
    if image is not None:
        return saveThumbImage(image, out, edge), 0, 0
    state, _error = ffmpegPosterFrame(path, out, 0.0, edge)
    return (str(out), 0, 0) if state == STATE_OK else (None, 0, 0)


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
