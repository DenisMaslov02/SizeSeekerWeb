"""Previews of the media gallery: tiles, large image views and video stills.

Everything generated goes to ``<data dir>/media/cache``; MTP transfers for
video stills go to ``<data dir>/media/tmp`` and are deleted right after use.
Sources are only read: Pillow opens images, ffmpeg/ffprobe get source files
as their only inputs (output is always a temp file in the cache folder that is
then moved into place), MTP phones are read through :mod:`wpd` (thumbnail
resource, or a whole file when that is explicitly asked for).

ffmpeg/ffprobe are looked up bundled (PyInstaller), in ``packaging/ffmpeg``
(development, see ``packaging/build.ps1``) and on PATH. Without them the app
works as before, only videos get no previews.

Tiles are made in the background after a source was indexed. The running app
also goes on by itself where tiles are missing (:meth:`PreviewManager.watch`).
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from PIL import Image, ImageOps

from . import child_job, wpd
from .media_index import MediaIndexManager, NotIndexedError, SourceDisconnectedError, UnknownSourceError
from .media_sources import LocalSource
from .system import one_line

log = logging.getLogger(__name__)

THUMB_SIZE = 320       # tiles: longest side in pixels
VIEW_SIZE = 1600       # large view of an image
FRAME_SIZE = 1280      # video stills
FRAME_COUNT = 6
JPEG_QUALITY = 85
TOOL_TIMEOUT = 60      # seconds per ffmpeg call
PROBE_TIMEOUT = 30     # seconds per ffprobe / "ffmpeg -version" call
FRAMES_TIMEOUT = 180   # all stills of one local video together
MTP_BYTES_PER_SECOND = 35 * 1024 * 1024  # measured on a Samsung phone (M1)
MTP_IN_MEMORY = 64 * 1024 * 1024         # larger images are transferred into a temp file
SPACE_RESERVE = 512 * 1024 * 1024        # left free on the data drive after a transfer
DEVICE_WAIT = 0.5      # on-demand requests wait this long for the phone, then answer "busy"
SOURCES_TTL = 5.0      # seconds the list of connected sources is reused
SIZE_TTL = 5.0         # seconds the cache size is reused
WATCH_INTERVAL = 20.0  # seconds between two looks for plugged in sources (opens the phone for a moment)
UNPLUGGED_AFTER = 2    # looks in a row without a source: one can fail while the phone is busy
SOURCE_GONE = "source_disconnected"  # error code of a run, translated by the UI
CREATE_NO_WINDOW = 0x08000000
DB_FILE = "previews.sqlite"
TRANSFER_PREFIX = "transfer-"
TRANSFER_FILE = re.compile(re.escape(TRANSFER_PREFIX) + ".*", re.DOTALL)
PART_FILE = re.compile(r"\.[0-9a-f]{40}\.[0-9a-f]{32}\.part")  # see PreviewCache.store
LOCK_PAUSES = (0.05, 0.1, 0.25, 0.6)  # seconds between five tries with a file another program has open


# ---------------------------------------------------------------- errors
class PreviewError(Exception):
    """Base class; ``reason`` is a short machine-readable text."""

    def __init__(self, reason: str = "") -> None:
        super().__init__(reason)
        self.reason = reason


class NoPreviewError(PreviewError):
    """No preview can be made (format not supported, file broken, device has no thumbnail)."""


class FfmpegMissingError(PreviewError):
    """A video preview needs ffmpeg, which was not found."""


class NotCachedError(PreviewError):
    """Not in the cache and the source is not connected."""


class SourceGoneError(NotCachedError):
    """The source was disconnected meanwhile (checked: folder gone, phone cannot be opened)."""


class IndexOutdatedError(PreviewError):
    """The local file changed or vanished since it was indexed."""


class WrongKindError(PreviewError):
    """E.g. video stills of an image."""


class DeviceBusyError(PreviewError):
    """The phone is busy with another transfer."""


class DeviceError(PreviewError):
    """The phone could not be read (locked, unplugged, COM error)."""


class PreviewsBusyError(PreviewError):
    """Previews are being generated (start/clear refused)."""


class FramesJobBusyError(PreviewError):
    """A transfer for video stills is already running."""


class InsufficientSpaceError(PreviewError):
    """Not enough free space in the data folder for the transfer."""


class CacheLockedError(PreviewError):
    """The finished preview could not be put into the cache: another program keeps it open."""


class _Failed(Exception):
    """Generation of one preview failed; recorded so it is not retried."""


# ---------------------------------------------------------------- ffmpeg
@dataclass(frozen=True)
class Tools:
    ffmpeg: str | None = None
    ffprobe: str | None = None
    version: str | None = None
    origin: str | None = None   # "bundled" | "repo" | "path"
    license: str | None = None  # "LGPL" | "GPL"

    @property
    def available(self) -> bool:
        return bool(self.ffmpeg and self.ffprobe)


def tool_dirs() -> list[tuple[str, Path]]:
    """Where bundled/development ffmpeg builds live, in search order."""
    dirs = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs.append(("bundled", Path(meipass) / "ffmpeg"))
        dirs.append(("bundled", Path(sys.executable).resolve().parent / "ffmpeg"))
    dirs.append(("repo", Path(__file__).resolve().parent.parent / "packaging" / "ffmpeg"))
    return dirs


def find_tools(dirs: list[tuple[str, Path]] | None = None, which=shutil.which, version=None) -> Tools:
    """ffmpeg + ffprobe from the first place that has both; ``Tools()`` if none."""
    exe = ".exe" if os.name == "nt" else ""
    version = version or ffmpeg_version
    found = None
    for origin, folder in tool_dirs() if dirs is None else dirs:
        ffmpeg, ffprobe = Path(folder) / f"ffmpeg{exe}", Path(folder) / f"ffprobe{exe}"
        if ffmpeg.is_file() and ffprobe.is_file():
            found = Tools(str(ffmpeg), str(ffprobe), origin=origin)
            break
    if found is None:
        ffmpeg, ffprobe = which("ffmpeg"), which("ffprobe")
        if ffmpeg and ffprobe:
            found = Tools(ffmpeg, ffprobe, origin="path")
    if found is None:
        log.info("ffmpeg not found: videos get no previews")
        return Tools()
    info = version(found.ffmpeg)
    if info is None:
        log.warning("ffmpeg at %s does not run: videos get no previews", found.ffmpeg)
        return Tools()
    tools = replace(found, version=info[0], license=info[1])
    log.info("using ffmpeg %s (%s, %s)", tools.version, tools.license, tools.origin)
    return tools


def ffmpeg_version(ffmpeg: str) -> tuple[str, str] | None:
    """(version, "LGPL" | "GPL") from ``ffmpeg -version``, None if it does not run."""
    result = run_tool([ffmpeg, "-version"], PROBE_TIMEOUT)
    if result is None or result.returncode != 0:
        return None
    text = result.stdout.decode("utf-8", "replace")
    m = re.match(r"\s*ffmpeg version (\S+)", text)
    license_ = "GPL" if "--enable-gpl" in text else "LGPL"
    return (m.group(1) if m else "unknown"), license_


def run_tool(args: list[str], timeout: float) -> subprocess.CompletedProcess | None:
    """Run ffmpeg/ffprobe without a shell or window; None on timeout or start failure.

    Like ``subprocess.run``, but the process also ends when the app is killed.
    """
    try:
        with subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        ) as process:
            try:
                child_job.tie(process)
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()  # ends the threads that read the output
                raise
            except BaseException:
                process.kill()
                raise
            return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        log.warning("%s timed out after %s s", Path(args[0]).name, timeout)
    except OSError as exc:
        log.warning("%s could not be started: %s", Path(args[0]).name, exc)
    return None


def probe_command(ffprobe: str, source: str) -> list[str]:
    """Duration of ``source`` in seconds on stdout."""
    return [ffprobe, "-v", "error", "-protocol_whitelist", "file",
            "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", source]


def frame_command(ffmpeg: str, source: str, seconds: float, size: int, output: str) -> list[str]:
    """One frame at ``seconds`` (fast seek: ``-ss`` before ``-i``), fitted into
    ``size`` x ``size`` (never enlarged), as a JPEG into ``output``.

    ``source`` is only read; ``-protocol_whitelist file`` keeps a disguised
    playlist from reaching the network.
    """
    fit = f"scale=w='min(iw,{size})':h='min(ih,{size})':force_original_aspect_ratio=decrease"
    return [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file",
            "-ss", f"{max(seconds, 0.0):.3f}", "-i", source,
            "-map", "0:v:0", "-frames:v", "1", "-an", "-sn", "-dn", "-vf", fit,
            "-c:v", "mjpeg", "-q:v", "3", "-f", "image2", "-update", "1", "-y", output]


def frame_times(duration: float, count: int = FRAME_COUNT) -> list[float]:
    """Evenly spread: at (i + 0.5) / count of the duration."""
    return [duration * (i + 0.5) / count for i in range(count)]


def tile_time(duration: float | None) -> float:
    """Where the tile of a video is taken: a little into it, past black intros."""
    return 0.0 if not duration else min(duration * 0.1, 5.0)


# ---------------------------------------------------------------- images
def render_image(source, size: int, output) -> None:
    """``source`` (path or file object) fitted into ``size`` x ``size``, upright, as JPEG."""
    try:
        with Image.open(source) as img:
            img.draft("RGB", (size, size))  # JPEG: decode at a smaller scale
            img = ImageOps.exif_transpose(img)
            img.thumbnail((size, size))
            if img.mode in ("RGBA", "LA", "P", "PA"):
                img = img.convert("RGBA")
                flat = Image.new("RGB", img.size, (255, 255, 255))
                flat.paste(img, mask=img.getchannel("A"))
                img = flat
            elif img.mode != "RGB":
                img = img.convert("RGB")
            img.save(output, "JPEG", quality=JPEG_QUALITY, optimize=True)
    except Image.UnidentifiedImageError:
        raise _Failed("unsupported_format") from None
    except (OSError, ValueError, Image.DecompressionBombError, SyntaxError) as exc:
        raise _Failed(f"unreadable: {type(exc).__name__}") from None


def cache_key(source_id: str, path: str, size: int, mtime: float | None, kind: str) -> str:
    """Content-dependent file name: a changed file (size or date) gets a new key."""
    raw = json.dumps([source_id, path, size, mtime, kind])
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:40]


# ---------------------------------------------------------------- cache
class PreviewCache:
    """``<data dir>/media/cache``: ``<key>.jpg`` files plus a small SQLite file
    with video durations and failed previews. ``tmp`` sits next to it."""

    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder)
        self.tmp = self.folder.parent / "tmp"
        self._lock = threading.Lock()
        self._size: tuple[float, dict] | None = None
        self.retries = 0  # how often a file was tried again because another program had it open
        self.sleep = time.sleep

    # -- files
    def path(self, key: str) -> Path:
        return self.folder / f"{key}.jpg"

    def has(self, key: str) -> bool:
        return self.path(key).is_file()

    def keys(self) -> set[str]:
        """The keys of all cached files, read in one go."""
        try:
            return {name[:-4] for name in os.listdir(self.folder) if name.endswith(".jpg")}
        except OSError:
            return set()

    def get(self, key: str) -> bytes | None:
        try:
            return self.path(key).read_bytes()
        except OSError:
            return None

    def ensure(self) -> None:
        for folder in (self.folder, self.tmp):
            folder.mkdir(parents=True, exist_ok=True)  # <data dir>/media/cache and /tmp only

    def _patiently(self, action, done=None) -> None:
        """``action()``, again for about a second while another program has the file open.

        Virus scanners and the Windows search open new files for a moment
        (WinError 32). ``done()``: what the action is for is already there.
        """
        for pause in (*LOCK_PAUSES, None):
            try:
                action()
                return
            except PermissionError:
                if done is not None and done():
                    return
                if pause is None:
                    raise
            with self._lock:
                self.retries += 1
            self.sleep(pause)

    def store(self, key: str, render, name: str) -> None:
        """``render(path)`` writes a JPEG to a temp file, which then becomes ``<key>.jpg``.

        ``name`` is the file the preview is for, as shown in the log.
        """
        self.ensure()
        part, target = self.folder / f".{key}.{uuid.uuid4().hex}.part", self.path(key)
        try:
            render(str(part))
            try:
                self._patiently(lambda: _check_jpeg(part))
                # temp file -> cache file, both in the cache folder. The same key means the same
                # content: if another request was faster its file is as good as this one.
                self._patiently(lambda: os.replace(part, target), target.is_file)
            except PermissionError as exc:
                log.warning("preview of %s not saved: cache_locked (WinError %s)", one_line(name),
                            getattr(exc, "winerror", None))
                raise CacheLockedError("cache_locked") from None
            self._size = None
        finally:
            self.discard(part)

    def temp_file(self, suffix: str) -> Path:
        self.ensure()
        return self.tmp / f"{TRANSFER_PREFIX}{uuid.uuid4().hex}{suffix}"

    def discard(self, path) -> None:
        """Remove one of our own temp files (only ever inside the cache or tmp folder)."""
        path = Path(path)
        if path.parent not in (self.folder, self.tmp):
            raise ValueError(f"not a preview temp file: {path}")
        try:
            self._patiently(lambda: os.remove(path))  # own temp file in <data dir>/media/cache or /tmp
        except FileNotFoundError:
            pass
        except PermissionError as exc:
            log.warning("temp file %s stays until the next start: open in another program (WinError %s)",
                        path.name, getattr(exc, "winerror", None))
        except OSError:
            log.warning("could not remove temp file %s", path, exc_info=True)

    def discard_leftovers(self) -> None:
        """Temp files a crashed run or another program left behind."""
        for folder, pattern in ((self.tmp, TRANSFER_FILE), (self.folder, PART_FILE)):
            try:
                names = os.listdir(folder)
            except OSError:
                continue
            for name in names:
                if pattern.fullmatch(name):
                    self.discard(folder / name)

    def clear(self) -> None:
        """Delete the cache and tmp folders (and nothing else)."""
        with self._lock:
            for folder in (self.folder, self.tmp):
                shutil.rmtree(folder, ignore_errors=True)  # <data dir>/media/cache and /tmp only
            self._size = None

    def size(self) -> dict:
        now = time.monotonic()
        if self._size is not None and now - self._size[0] < SIZE_TTL:
            return self._size[1]
        total = files = 0
        for folder in (self.folder, self.tmp):
            try:
                with os.scandir(folder) as it:
                    for entry in it:
                        if entry.is_file(follow_symlinks=False):
                            files += 1
                            total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                pass
        result = {"bytes": total, "files": files}
        self._size = (now, result)
        return result

    # -- durations and failures
    @contextmanager
    def _db(self, write: bool):
        with self._lock:
            path = self.folder / DB_FILE
            if not write and not path.exists():
                yield None
                return
            if write:
                self.ensure()
            db = sqlite3.connect(path, timeout=10)
            try:
                db.execute("CREATE TABLE IF NOT EXISTS durations (key TEXT PRIMARY KEY, seconds REAL NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS failures (key TEXT PRIMARY KEY, reason TEXT NOT NULL)")
                yield db
                db.commit()
            finally:
                db.close()

    def set_duration(self, key: str, seconds: float) -> None:
        with self._db(True) as db:
            db.execute("INSERT OR REPLACE INTO durations VALUES (?, ?)", (key, float(seconds)))

    def durations(self, keys: list[str]) -> dict[str, float]:
        found: dict[str, float] = {}
        with self._db(False) as db:
            if db is None:
                return found
            for start in range(0, len(keys), 500):
                chunk = keys[start:start + 500]
                marks = ",".join("?" * len(chunk))
                found.update(db.execute(f"SELECT key, seconds FROM durations WHERE key IN ({marks})", chunk))
        return found

    def set_failure(self, key: str, reason: str) -> None:
        with self._db(True) as db:
            db.execute("INSERT OR REPLACE INTO failures VALUES (?, ?)", (key, reason[:200]))

    def failure(self, key: str) -> str | None:
        with self._db(False) as db:
            if db is None:
                return None
            row = db.execute("SELECT reason FROM failures WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def failures(self) -> set[str]:
        """The keys of all failed previews, read in one go."""
        with self._db(False) as db:
            return set() if db is None else {row[0] for row in db.execute("SELECT key FROM failures")}


def _check_jpeg(path: Path) -> None:
    try:
        if path.stat().st_size == 0:
            raise _Failed("empty output")
        with Image.open(path) as img:
            if img.format != "JPEG":
                raise _Failed("output is no JPEG")
    except PermissionError:  # open in another program: says nothing about the output
        raise
    except (OSError, Image.UnidentifiedImageError):
        raise _Failed("no output") from None


# ---------------------------------------------------------------- one file
@dataclass
class Item:
    """An indexed media file (from :meth:`MediaIndexManager.file_entry`)."""
    source_id: str
    entry: dict

    @property
    def path(self) -> str:
        return self.entry["path"]

    def key(self, kind: str) -> str:
        return cache_key(self.source_id, self.path, self.entry["size"], self.entry["mtime"], kind)


# ---------------------------------------------------------------- background run
class PreviewRun:
    """Tiles for all media files of one source, in folder order."""

    def __init__(self, manager: "PreviewManager", source, entries: list[dict]) -> None:
        self.manager = manager
        self.source = source
        self.entries = entries
        self.state = "pending"  # pending | running | done | cancelled | error
        self.error_message: str | None = None
        self.total = len(entries)
        self.done = self.made = self.errors = 0
        self.current = ""
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self._cancel = threading.Event()

    @property
    def finished(self) -> bool:
        return self.state in ("done", "cancelled", "error")

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        self.state = "running"
        self.started_at = time.time()
        retries = self.manager.cache.retries
        opened = False
        outcome = message = None
        try:
            if self.source.type == "mtp":
                with self.source.open() as dev:
                    opened = True
                    outcome = self._loop(dev)
            else:
                outcome = self._loop(None)
        except Exception as exc:  # noqa: BLE001 - reported in the status
            log.warning("preview run: %s could not be opened or closed", one_line(self.source.name), exc_info=True)
            if outcome is None:  # closing an unplugged phone may fail too: the loop's outcome stays
                outcome = "error"
                message = (str(exc) or type(exc).__name__) if opened else SOURCE_GONE
        if outcome == "gone":
            outcome, message = "error", SOURCE_GONE
        self.error_message = message
        self.finished_at = time.time()
        log.info("previews of %s (%s): %s, %d of %d files, %d made, %d errors, %d retries of locked files",
                 one_line(self.source.name), self.source.id, one_line(f"{outcome} ({message})" if message else outcome),
                 self.done, self.total, self.made, self.errors, self.manager.cache.retries - retries)
        if message == SOURCE_GONE and self.made:
            self.manager._unplugged(self.source.id)
        self.state = outcome

    def _loop(self, dev) -> str:
        """"done", "cancelled" or "gone". Errors of single files never end the run,
        only a source that is known to be disconnected does."""
        for entry in self.entries:
            if self._cancel.is_set():
                return "cancelled"
            self.current = entry["path"]
            try:
                if self.manager._ensure_thumb(self.source, Item(self.source.id, entry), dev, self._cancel):
                    self.made += 1
            except SourceGoneError:
                return "gone"
            except PreviewError:
                self.errors += 1
            except Exception:  # noqa: BLE001 - counted, the next file may work
                log.info("tile of %s failed", one_line(entry["path"]), exc_info=True)
                self.errors += 1
            self.done += 1
        return "cancelled" if self._cancel.is_set() else "done"

    def status(self) -> dict:
        return {
            "state": self.state, "error": self.error_message, "source": self.source.id,
            "done": self.done, "total": self.total, "made": self.made, "errors": self.errors,
            "current": self.current, "started_at": self.started_at, "finished_at": self.finished_at,
        }


# ---------------------------------------------------------------- MTP stills
class FramesJob:
    """Transfers one MTP video (its LRV if there is one) into ``<data>/media/tmp``,
    renders the stills and deletes the transfer file again - also on error/cancel."""

    def __init__(self, manager: "PreviewManager", source, item: Item, object_id: str, size: int,
                 suffix: str) -> None:
        self.manager, self.source, self.item = manager, source, item
        self.object_id, self.total, self.suffix = object_id, size, suffix
        self.state = "pending"  # pending | transferring | rendering | done | cancelled | error
        self.error_message: str | None = None
        self.bytes = 0
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self._cancel = threading.Event()

    @property
    def finished(self) -> bool:
        return self.state in ("done", "cancelled", "error")

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        self.started_at = time.time()
        cache = self.manager.cache
        target = None
        try:
            if self.manager._frames_cached(self.item):
                self.state = "done"
                return
            self.manager._check_space(self.total)
            target = cache.temp_file(self.suffix)
            self.state = "transferring"
            with self.manager._device(self.source, None, self.item.path) as dev:
                with open(target, "xb") as out, closing(dev.read(self.object_id)) as blocks:
                    for block in blocks:
                        if self._cancel.is_set():
                            self.state = "cancelled"
                            return
                        out.write(block)
                        self.bytes += len(block)
            if self._cancel.is_set():
                self.state = "cancelled"
                return
            self.state = "rendering"
            self.manager._render_frames(self.item, str(target), self._cancel)
            self.state = "cancelled" if self._cancel.is_set() else "done"
        except Exception as exc:  # noqa: BLE001 - reported in the status
            if not isinstance(exc, CacheLockedError):  # PreviewCache.store has logged that one
                log.warning("stills of %s failed", one_line(self.item.path), exc_info=True)
            self.state = "error"
            self.error_message = getattr(exc, "reason", "") or str(exc) or type(exc).__name__
        finally:
            if target is not None:
                cache.discard(target)
            self.finished_at = time.time()

    def status(self) -> dict:
        return {
            "state": self.state, "error": self.error_message, "source": self.item.source_id,
            "path": self.item.path, "bytes": self.bytes, "total": self.total,
            "started_at": self.started_at, "finished_at": self.finished_at,
        }


# ---------------------------------------------------------------- manager
def _ready(source) -> bool:
    """Connected and readable: a phone shows no storage until it is unlocked."""
    return source.connected and (source.type != "mtp" or source.space()[0] is not None)


class PreviewManager:
    """Previews of all media sources; registers itself as ``media.previews``."""

    def __init__(self, media: MediaIndexManager, tools: Tools | None = None, auto: bool = True,
                 runner=None) -> None:
        self.media = media
        self.cache = PreviewCache(media.base / "cache")
        self.auto = auto
        self._tools = tools
        self._run_tool = runner or run_tool
        self.run: PreviewRun | None = None
        self.job: FramesJob | None = None
        self.pending: list[str] = []
        self._lock = threading.RLock()
        self._sources: tuple[float, dict] = (-1e9, {})
        self._stop: threading.Event | None = None  # of the watcher
        self._resumed: set[str] = set()       # had their run since they were plugged in (or the app started)
        self._declined: set[str] = set()      # cancelled by the user: no run on its own until the next start
        self._absent: dict[str, int] = {}     # resumed sources: looks in a row without them
        self._cleared = False                 # the cache was emptied: do not fill it again at once
        self._epoch = 0                       # changes whenever the user or a run changes the situation
        media.previews = self
        media.on_indexed = self._indexed
        self.cache.discard_leftovers()

    # -- helpers
    @property
    def tools(self) -> Tools:
        with self._lock:
            if self._tools is None:
                self._tools = find_tools()
            return self._tools

    def _source(self, source_id: str):
        stamp, sources = self._sources
        if time.monotonic() - stamp > SOURCES_TTL:
            sources = {s.id: s for s in self.media.provider.sources()}
            self._sources = (time.monotonic(), sources)
        return sources.get(source_id)

    def _connected(self, source_id: str):
        source = self._source(source_id)
        return source if source is not None and source.connected else None

    def _item(self, source_id: str, path: str) -> Item:
        return Item(source_id, self.media.file_entry(source_id, path))

    @contextmanager
    def _device(self, source, wait: float | None, path: str):
        """The phone, opened read-only, with the WPD lock held throughout. ``path``: what for (log)."""
        if wait is None:
            wpd.LOCK.acquire()
        elif not wpd.LOCK.acquire(timeout=wait):
            raise DeviceBusyError("device_busy")
        try:
            with source.open() as dev:
                yield dev
        except (PreviewError, _Failed):
            raise
        except Exception as exc:  # noqa: BLE001 - COM errors of a locked or unplugged phone
            log.info("device access for %s failed", one_line(path), exc_info=True)
            raise DeviceError("device_error") from exc
        finally:
            wpd.LOCK.release()

    @staticmethod
    def _local_path(source, item: Item, name: str | None = None) -> str:
        """Absolute path of an indexed file (or of a side file next to it)."""
        parts = item.path.split("/")
        if name is not None:
            parts[-1] = name
        return os.path.join(source.path, *parts)

    @staticmethod
    def _check_unchanged(path: str, entry: dict) -> None:
        try:
            st = os.stat(path)
        except OSError:
            raise IndexOutdatedError("file_missing") from None
        mtime = entry["mtime"]
        if st.st_size != entry["size"] or (mtime is not None and abs(st.st_mtime - mtime) > 0.001):
            raise IndexOutdatedError("file_changed")

    def _check_space(self, size: int) -> None:
        self.cache.ensure()
        free = shutil.disk_usage(self.cache.tmp).free
        if free < size + SPACE_RESERVE:
            raise InsufficientSpaceError("insufficient_space")

    # -- ffmpeg
    def _probe(self, source: str) -> float | None:
        tools = self.tools
        result = self._run_tool(probe_command(tools.ffprobe, source), PROBE_TIMEOUT)
        if result is None or result.returncode != 0:
            return None
        try:
            seconds = float(result.stdout.decode("ascii", "replace").strip().splitlines()[0])
        except (ValueError, IndexError):
            return None
        return seconds if math.isfinite(seconds) and seconds > 0 else None

    def _frame(self, item: Item, kind: str, source: str, seconds: float, size: int,
               timeout: float = TOOL_TIMEOUT) -> None:
        tools = self.tools

        def render(output):
            result = self._run_tool(frame_command(tools.ffmpeg, source, seconds, size, output), timeout)
            if result is None:
                raise _Failed("ffmpeg timed out")
            if result.returncode != 0:
                tail = result.stderr.decode("utf-8", "replace").strip()[-300:]
                log.info("ffmpeg failed for %s (%s): %s", one_line(item.path), result.returncode, one_line(tail))
                raise _Failed(f"ffmpeg exit {result.returncode}")

        self.cache.store(item.key(kind), render, item.path)

    def _render_frames(self, item: Item, source: str, cancel: threading.Event | None = None) -> float:
        """The six stills of ``source`` into the cache; returns the duration."""
        if not self.tools.available:
            raise FfmpegMissingError("ffmpeg_missing")
        deadline = time.monotonic() + FRAMES_TIMEOUT
        duration = self._probe(source)
        if duration is None:
            raise _Failed("no duration")
        self.cache.set_duration(item.key("media"), duration)
        for i, seconds in enumerate(frame_times(duration)):
            if cancel is not None and cancel.is_set():
                break
            if self.cache.has(item.key(f"frame-{i}")):
                continue
            left = deadline - time.monotonic()
            if left <= 0:
                raise _Failed("timed out")
            self._frame(item, f"frame-{i}", source, seconds, FRAME_SIZE, min(TOOL_TIMEOUT, left))
        return duration

    # -- tiles
    def _ensure_thumb(self, source, item: Item, dev=None, cancel: threading.Event | None = None) -> bool:
        """Make the tile unless cached or known to fail. True if one was made."""
        key = item.key("thumb")
        if self.cache.has(key) or self.cache.failure(key) is not None:
            return False
        try:
            if source.type == "mtp":
                if dev is not None:
                    while not wpd.LOCK.acquire(timeout=0.5):  # a transfer may hold the phone
                        if cancel is not None and cancel.is_set():
                            return False
                    try:
                        self._mtp_thumb(source, item, dev)
                    finally:
                        wpd.LOCK.release()
                else:
                    with self._device(source, DEVICE_WAIT, item.path) as opened:
                        self._mtp_thumb(source, item, opened)
            else:
                try:
                    self._local_thumb(source, item)
                except (_Failed, IndexOutdatedError, OSError):
                    if not os.path.isdir(source.path):  # drive or folder unplugged, not a broken file
                        raise SourceGoneError(SOURCE_GONE) from None
                    raise
        except _Failed as exc:
            self.cache.set_failure(key, str(exc))
            raise NoPreviewError(str(exc)) from None
        return True

    def _local_thumb(self, source, item: Item) -> None:
        entry = item.entry
        path = self._local_path(source, item)
        self._check_unchanged(path, entry)
        key = item.key("thumb")
        if entry["kind"] == "image":
            self.cache.store(key, lambda out: render_image(path, THUMB_SIZE, out), item.path)
            return
        tools = self.tools
        made = False
        if entry["thm"]:  # GoPro: the camera's own small JPEG
            try:
                thm = self._local_path(source, item, entry["thm"])
                self.cache.store(key, lambda out: render_image(thm, THUMB_SIZE, out), item.path)
                made = True
            except _Failed:
                log.info("unusable THM next to %s", one_line(item.path))
        duration = None
        if tools.available:
            lrv = self._local_path(source, item, entry["lrv"]) if entry["lrv"] else None
            duration = self._probe(lrv if lrv and os.path.isfile(lrv) else path)
            if duration is not None:
                self.cache.set_duration(item.key("media"), duration)
        if made:
            return
        if not tools.available:
            raise FfmpegMissingError("ffmpeg_missing")
        try:
            self._frame(item, "thumb", path, tile_time(duration), THUMB_SIZE)
        except _Failed:
            if not tile_time(duration):
                raise
            self._frame(item, "thumb", path, 0.0, THUMB_SIZE)  # e.g. wrong duration: the very first frame

    @staticmethod
    def _read_device(source, dev, object_id: str, path: str, read):
        """``read(dev)``; if that raises, once more in a fresh session to tell apart:

        * the phone cannot be opened any more: SourceGoneError;
        * it opens, the object is there, but reading fails again: _Failed, so the
          file is remembered (phones answer E_FAIL for images without a thumbnail);
        * the object itself is not readable (deleted, storage locked): DeviceError,
          an error of this run only.

        ``path`` is the file as shown in the log.
        """
        try:
            return read(dev)
        except Exception as exc:  # noqa: BLE001 - COM errors
            log.debug("device read failed, trying a fresh session: %s", exc)
        try:
            with source.open() as fresh:
                return read(fresh)
        except Exception as exc:  # noqa: BLE001
            failure = exc
        opened = readable = False
        try:
            with source.open() as fresh:  # opened after the failure: still connected?
                opened = True
                readable = fresh.object_info(object_id).size is not None
        except Exception:  # noqa: BLE001
            if not opened:
                raise SourceGoneError(SOURCE_GONE) from None
        code = wpd.hresult(failure)
        if code in wpd.UNREADABLE_OBJECT:
            log.info("no preview from the device for %s (0x%08X)", one_line(path), code)
        else:
            log.info("no preview from the device for %s", one_line(path), exc_info=failure)
        if not readable:
            raise DeviceError("object_not_readable")
        raise _Failed("device gives no thumbnail")

    def _mtp_thumb(self, source, item: Item, dev) -> None:
        """Tile from the THM file or the device's thumbnail resource - never the whole file."""
        entry = item.entry
        key = item.key("thumb")
        data = None
        if entry["kind"] == "video":
            seconds = dev.duration(entry["object_id"])
            if seconds:
                self.cache.set_duration(item.key("media"), seconds)
            if entry["thm_object_id"]:
                def read_thm(device):
                    with closing(device.read(entry["thm_object_id"], limit=MTP_IN_MEMORY)) as blocks:
                        return b"".join(blocks)

                try:
                    thm = item.path.removesuffix(entry["name"]) + entry["thm"]
                    data = self._read_device(source, dev, entry["thm_object_id"], thm, read_thm)
                    self.cache.store(key, lambda out: render_image(io.BytesIO(data), THUMB_SIZE, out), item.path)
                    return
                except (_Failed, DeviceError):
                    log.info("unusable THM next to %s", one_line(item.path))
        data = self._read_device(source, dev, entry["object_id"], item.path,
                                 lambda d: d.thumbnail(entry["object_id"]))
        if not data:
            log.info("no preview from the device for %s (no_thumbnail)", one_line(item.path))
            raise _Failed("device has no thumbnail")
        self.cache.store(key, lambda out: render_image(io.BytesIO(data), THUMB_SIZE, out), item.path)

    # -- public: single previews
    def thumb(self, source_id: str, path: str) -> tuple[str, bytes]:
        """(cache key, JPEG) of a tile, made on demand if the source is connected."""
        item = self._item(source_id, path)
        key = item.key("thumb")
        data = self.cache.get(key)
        if data is not None:
            return key, data
        reason = self.cache.failure(key)
        if reason is not None:
            raise NoPreviewError(reason)
        source = self._connected(source_id)
        if source is None:
            raise NotCachedError("not_cached")
        self._ensure_thumb(source, item)
        data = self.cache.get(key)
        if data is None:
            raise NoPreviewError("not made")
        return key, data

    def view(self, source_id: str, path: str) -> tuple[str, bytes]:
        """(cache key, JPEG) of an image scaled to at most VIEW_SIZE pixels."""
        item = self._item(source_id, path)
        if item.entry["kind"] != "image":
            raise WrongKindError("not_an_image")
        key = item.key("view")
        data = self.cache.get(key)
        if data is not None:
            return key, data
        reason = self.cache.failure(key)
        if reason is not None:
            raise NoPreviewError(reason)
        source = self._connected(source_id)
        if source is None:
            raise NotCachedError("not_cached")
        try:
            if source.type == "mtp":
                self._mtp_view(source, item, key)
            else:
                path_ = self._local_path(source, item)
                self._check_unchanged(path_, item.entry)
                self.cache.store(key, lambda out: render_image(path_, VIEW_SIZE, out), item.path)
        except _Failed as exc:
            self.cache.set_failure(key, str(exc))
            raise NoPreviewError(str(exc)) from None
        data = self.cache.get(key)
        if data is None:
            raise NoPreviewError("not made")
        return key, data

    def _mtp_view(self, source, item: Item, key: str) -> None:
        size = item.entry["size"]
        object_id = item.entry["object_id"]
        if size <= MTP_IN_MEMORY:
            with self._device(source, DEVICE_WAIT, item.path) as dev:
                with closing(dev.read(object_id, limit=MTP_IN_MEMORY + 1)) as blocks:
                    data = b"".join(blocks)
            self.cache.store(key, lambda out: render_image(io.BytesIO(data), VIEW_SIZE, out), item.path)
            return
        self._check_space(size)
        target = self.cache.temp_file(os.path.splitext(item.entry["name"])[1])
        try:
            with self._device(source, DEVICE_WAIT, item.path) as dev:
                with open(target, "xb") as out, closing(dev.read(object_id)) as blocks:
                    for block in blocks:
                        out.write(block)
            self.cache.store(key, lambda out: render_image(str(target), VIEW_SIZE, out), item.path)
        finally:
            self.cache.discard(target)

    def frames(self, source_id: str, path: str) -> dict:
        """Stills of a video: cached, made now (local) or ``needs_transfer`` (MTP)."""
        item = self._item(source_id, path)
        if item.entry["kind"] != "video":
            raise WrongKindError("not_a_video")
        result = {"path": item.path, "available": False, "count": FRAME_COUNT, "needs_transfer": False,
                  "size": None, "estimated_seconds": None, "duration": None}
        if not self._frames_cached(item):
            source = self._connected(source_id)
            if source is None:
                raise NotCachedError("not_cached")
            if not self.tools.available:  # before offering a transfer that could not be used
                raise FfmpegMissingError("ffmpeg_missing")
            if source.type == "mtp":
                _object_id, size, _suffix = self._transfer_target(source, item)
                result.update(needs_transfer=True, size=size,
                              estimated_seconds=round(size / MTP_BYTES_PER_SECOND, 1))
                return result
            local = self._local_path(source, item)
            self._check_unchanged(local, item.entry)
            lrv = self._local_path(source, item, item.entry["lrv"]) if item.entry["lrv"] else None
            try:
                self._render_frames(item, lrv if lrv and os.path.isfile(lrv) else local)
            except _Failed as exc:
                raise NoPreviewError(str(exc)) from None
        result["available"] = True
        result["duration"] = self.cache.durations([item.key("media")]).get(item.key("media"))
        return result

    def _frames_cached(self, item: Item) -> bool:
        return all(self.cache.has(item.key(f"frame-{i}")) for i in range(FRAME_COUNT))

    def _transfer_target(self, source, item: Item) -> tuple[str, int, str]:
        """(object id, size, suffix) of what a transfer would copy: the LRV if there is one."""
        entry = item.entry
        if entry["lrv_object_id"]:
            try:
                with self._device(source, DEVICE_WAIT, item.path) as dev:
                    size = dev.object_info(entry["lrv_object_id"]).size
                if size:
                    return entry["lrv_object_id"], int(size), ".mp4"
            except DeviceBusyError:
                raise
            except Exception:  # noqa: BLE001 - fall back to the video itself
                log.info("size of the LRV next to %s not readable", one_line(item.path), exc_info=True)
        return entry["object_id"], int(entry["size"]), os.path.splitext(entry["name"])[1] or ".mp4"

    def frame(self, source_id: str, path: str, index: int) -> tuple[str, bytes]:
        item = self._item(source_id, path)
        key = item.key(f"frame-{index}")
        data = self.cache.get(key)
        if data is None:
            raise NotCachedError("not_cached")
        return key, data

    def annotate(self, source_id: str, files: list[dict], folder: str) -> None:
        """Add ``thumb`` (cached?) and ``duration`` (seconds or None) to gallery entries."""
        keys = []
        for f in files:
            path = f"{folder}/{f['name']}" if folder else f["name"]
            f["thumb"] = self.cache.has(cache_key(source_id, path, f["size"], f["mtime"], "thumb"))
            keys.append(cache_key(source_id, path, f["size"], f["mtime"], "media"))
        known = self.cache.durations(keys)
        for f, key in zip(files, keys):
            f["duration"] = known.get(key)

    # -- files in target folders (media_plan.TargetBrowser: only files it listed itself)
    @staticmethod
    def _target_source(folder: str) -> LocalSource:
        """Stands in for a source; its id can never be one of a real source."""
        return LocalSource(f"target:{folder}", folder, folder, "folder", None)

    def target_thumb(self, path: str, kind: str, st: os.stat_result) -> tuple[str, bytes]:
        """(cache key, JPEG) of a local file outside the sources, whose current state is ``st``."""
        folder, name = os.path.split(path)
        source = self._target_source(folder)
        item = Item(source.id, {"path": name, "name": name, "size": st.st_size, "mtime": st.st_mtime,
                                "kind": kind, "thm": None, "lrv": None})
        self._ensure_thumb(source, item)
        key = item.key("thumb")
        data = self.cache.get(key)
        if data is None:
            raise NoPreviewError(self.cache.failure(key) or "not made")
        return key, data

    def annotate_target(self, folder: str, files: list[dict]) -> None:
        """:meth:`annotate` for the files of a target folder."""
        self.annotate(self._target_source(folder).id, files, "")

    # -- MTP stills job
    def start_frames_job(self, source_id: str, path: str) -> FramesJob:
        item = self._item(source_id, path)
        if item.entry["kind"] != "video":
            raise WrongKindError("not_a_video")
        source = self._source(source_id)
        if source is None or not source.connected:
            raise SourceDisconnectedError(source_id)
        if source.type != "mtp":
            raise WrongKindError("not_a_phone")
        if not self.tools.available:
            raise FfmpegMissingError("ffmpeg_missing")
        with self._lock:
            if self.job is not None and not self.job.finished:
                raise FramesJobBusyError("frames_job_running")
            object_id, size, suffix = self._transfer_target(source, item)
            self._check_space(size)
            job = FramesJob(self, source, item, object_id, size, suffix)
            self.job = job
        threading.Thread(target=job.run, daemon=True, name="sizeseeker-frames").start()
        return job

    def cancel_frames_job(self) -> bool:
        job = self.job
        if job is None or job.finished:
            return False
        job.cancel()
        return True

    # -- background tiles
    def _indexed(self, source_id: str) -> None:
        with self._lock:
            self._declined.discard(source_id)  # indexed again by the user: that includes the tiles
            if not self.auto:
                return
            if source_id not in self.pending:
                self.pending.append(source_id)
            self._start_next()

    def start(self, source_id: str) -> PreviewRun:
        """A run the user asked for."""
        with self._lock:
            run = self._start(source_id)
            self._declined.discard(source_id)
        return run

    def _start(self, source_id: str) -> PreviewRun:
        with self._lock:
            if self._running():
                raise PreviewsBusyError("previews_running")
            self._sources = (-1e9, {})  # fresh list: the source was just indexed / chosen
            source = self._source(source_id)
            entries = self.media.media_files(source_id)  # raises for unknown / not indexed
            if source is None or not source.connected:
                raise SourceDisconnectedError(source_id)
            run = PreviewRun(self, source, entries)
            self.run = run
            if source_id in self.pending:
                self.pending.remove(source_id)
            self._resumed.add(source_id)
            self._absent.pop(source_id, None)
            self._epoch += 1
        threading.Thread(target=self._run, args=(run,), daemon=True, name="sizeseeker-previews").start()
        return run

    def _run(self, run: PreviewRun) -> None:
        run.run()
        self._start_next()

    def _running(self) -> bool:
        return self.run is not None and not self.run.finished

    def _start_next(self) -> None:
        """The first waiting source that can be started, unless a run is going on.

        A source leaves the queue when its run is there, all under the lock, so
        that neither :meth:`cancel` nor the status can miss it.
        """
        with self._lock:
            while self.pending and not self._running():
                source_id = self.pending[0]
                try:
                    if self.media.indexing == source_id:  # queued again when that is done
                        self._unplugged(source_id)
                    else:
                        self._start(source_id)
                except SourceDisconnectedError:
                    log.info("previews of %s not started: not connected", source_id)
                    self._unplugged(source_id)
                except (UnknownSourceError, NotIndexedError):
                    log.info("previews of %s not started: no longer indexed", source_id)
                except Exception:  # noqa: BLE001 - next one
                    log.info("previews of %s not started", source_id, exc_info=True)
                if source_id in self.pending:
                    self.pending.remove(source_id)

    def cancel(self) -> bool:
        """End the run and the queue; none of these sources starts by itself again (see ``_declined``)."""
        with self._lock:
            self._epoch += 1
            stopped = list(self.pending)
            self.pending.clear()
            if self._running():
                self.run.cancel()
                stopped.append(self.run.source.id)
            self._declined.update(stopped)
        return bool(stopped)

    # -- going on by itself
    def watch(self, interval: float = WATCH_INTERVAL) -> None:
        """From now on make missing tiles: at once, and whenever an indexed source is plugged in.

        Called by the app only. Creating a manager never looks at drives or phones.
        """
        with self._lock:
            if self._stop is not None:
                return
            self._stop = stop = threading.Event()
        threading.Thread(target=self._watch, args=(stop, interval), daemon=True,
                         name="sizeseeker-preview-watch").start()

    def stop_watching(self) -> None:
        with self._lock:
            stop, self._stop = self._stop, None
        if stop is not None:
            stop.set()

    def _watch(self, stop: threading.Event, interval: float) -> None:
        reported = None
        while not stop.is_set():
            try:
                self.resume()
                reported = None
            except Exception as exc:  # noqa: BLE001 - the next look may work
                if repr(exc) != reported:  # not the same traceback every few seconds
                    log.warning("could not look for missing previews", exc_info=True)
                reported = repr(exc)
            stop.wait(interval)

    def resume(self) -> list[str]:
        """One look of the watcher: queues connected, indexed sources without all their tiles.

        Every source gets one such run per start of the app and per plugging in,
        not more: files that fail only for now would start it over and over.
        """
        with self._lock:
            if self._occupied():
                return []
            epoch = self._epoch
            indexed = set(self.media.indexed_ids()) - self._declined
        if not indexed:
            return []
        ready = {s.id: s for s in self.media.provider.sources() if _ready(s)}
        with self._lock:
            if epoch != self._epoch:
                return []
            self._note_absent(ready)
            if self._cleared:
                self._cleared = False
                self._resumed.update(ready)
            new = [s for s in ready.values() if s.id in indexed and s.id not in self._resumed]
        if not new:
            return []
        cached, failed = self.cache.keys(), self.cache.failures()
        missing = {s.id: self._missing(s, cached, failed) for s in new}
        with self._lock:
            if epoch != self._epoch or self._occupied():
                return []  # something happened meanwhile: the next look decides
            self._resumed.update(missing)
            found = [source_id for source_id, count in missing.items() if count]
            for source_id in found:
                log.info("%d previews of %s (%s) are missing: going on", missing[source_id],
                         one_line(ready[source_id].name), source_id)
            self.pending.extend(found)
            self._start_next()
        return found

    def _occupied(self) -> bool:
        return (self._running() or bool(self.pending) or self.media.indexing is not None
                or (self.job is not None and not self.job.finished))

    def _unplugged(self, source_id: str) -> None:
        """The next time the source is seen counts as plugged in."""
        with self._lock:
            self._resumed.discard(source_id)
            self._absent.pop(source_id, None)

    def _note_absent(self, ready: dict) -> None:
        for source_id in list(self._resumed):
            if source_id in ready:
                self._absent.pop(source_id, None)
                continue
            self._absent[source_id] = self._absent.get(source_id, 0) + 1
            if self._absent[source_id] >= UNPLUGGED_AFTER:
                self._unplugged(source_id)

    def _missing(self, source, cached: set[str], failed: set[str]) -> int:
        """How many tiles of ``source`` are neither cached nor known to fail, and can be made."""
        try:
            entries = self.media.media_files(source.id)
        except (sqlite3.Error, UnknownSourceError, NotIndexedError):
            log.warning("unreadable media index of %s", source.id)
            return 0
        no_ffmpeg = source.type != "mtp" and not self.tools.available
        count = 0
        for e in entries:
            if no_ffmpeg and e["kind"] == "video" and not e["thm"]:
                continue
            key = cache_key(source.id, e["path"], e["size"], e["mtime"], "thumb")
            count += key not in cached and key not in failed
        return count

    def wait(self, timeout: float = 60) -> None:
        """Until no run or job is going on (tests)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if not self._running() and not self.pending and (self.job is None or self.job.finished):
                    return
            time.sleep(0.02)

    def clear_cache(self) -> None:
        with self._lock:
            if self._running() or (self.job is not None and not self.job.finished):
                raise PreviewsBusyError("previews_running")
            self._epoch += 1
            self._cleared = True
            self.cache.clear()

    def status(self) -> dict:
        tools = self.tools
        run, job = self.run, self.job
        return {
            "run": run.status() if run else None,
            "pending": list(self.pending),
            "job": job.status() if job else None,
            "ffmpeg": tools.available,
            "ffmpeg_version": tools.version,
            "ffmpeg_license": tools.license,
            "ffmpeg_origin": tools.origin,
            "cache": self.cache.size(),
        }
