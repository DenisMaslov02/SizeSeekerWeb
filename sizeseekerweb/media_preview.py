"""Previews of the media gallery: tiles, large image views, whole pictures and video stills.

Everything generated goes to ``<data dir>/media/cache``; MTP transfers go to
``<data dir>/media/tmp`` and are deleted right after use. Only videos that were
transferred whole stay there for playing, the PLAY_KEPT ones watched last, and
pictures for zooming in that the browser cannot get as they are (from a phone, HEIC,
DNG), as JPEGs, the FULL_KEPT ones looked at last. Both no longer than until the next
start. Local videos are played from where they are, and so are local pictures shown
whole if browsers know the format.
Sources are only read: Pillow opens images, ffmpeg/ffprobe get source files
as their only inputs (output is always a temp file in the cache folder that is
then moved into place), MTP phones are read through :mod:`wpd` (thumbnail
resource, or a whole file when that is explicitly asked for). Which object on
the phone belongs to an indexed file is looked up in every session
(:class:`media_sources.PhoneFiles`).

ffmpeg/ffprobe are looked up bundled (PyInstaller), in ``packaging/ffmpeg``
(development, see ``packaging/build.ps1``) and on PATH. Without them the app
works as before, only videos get no previews.

Tiles are made in the background after a source was indexed. For local sources
the same run then makes the stills of all videos, which can take many hours on a
slow drive and therefore comes after everything else: the tiles of other sources,
whatever is being looked at or played (:class:`Activity`), and copying, moving and
deleting (:mod:`media_transfer`), see :meth:`PreviewRun.turn`. The stills of a
video on a phone are only made when somebody asks for them. The running app also
goes on by itself where something is missing (:meth:`PreviewManager.watch`).
"""

from __future__ import annotations

import functools
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from PIL import Image, ImageOps

from . import child_job, system, wpd
from .media_index import MediaIndexManager, NotIndexedError, SourceDisconnectedError, UnknownSourceError
from .media_names import MEDIA_VIDEO_EXTENSIONS
from .media_sources import LocalSource, NotOnPhoneError, PhoneFiles, PhoneListingError
from .system import one_line

log = logging.getLogger(__name__)


def _heif_decoder() -> str | None:
    """Teaches Pillow HEIC/HEIF with pi-heif (a decoder only); which one it is, None without it.

    Without pi-heif, or if its DLLs do not load, HEIC/HEIF pictures get no previews, as before 1.3.1. pi-heif only
    gets the files heif_check lets through: some damaged ones would end the whole process.
    """
    try:
        import pi_heif
        libheif = pi_heif.libheif_version()  # loads the decoder: fails here, not with the first picture
    except (ImportError, OSError) as exc:
        log.warning("HEIC/HEIF pictures get no previews: %s", one_line(str(exc)))
        return None
    pi_heif.register_heif_opener()
    from . import heif_check  # needs pi-heif
    heif_check.register()
    decoder = f"pi-heif {pi_heif.__version__}, libheif {libheif}"
    log.info("HEIC/HEIF pictures: %s", decoder)
    return decoder


HEIF_DECODER = _heif_decoder()
THUMB_SIZE = 320       # tiles: longest side in pixels
VIEW_SIZE = 1600       # large view of an image
FULL_SIZE = 8192       # an image for zooming in, unless the original itself is sent
NEAR_HALF = 0.94       # see zoom_box
LARGEST_PICTURE = 205_000_000  # pixels of a JPEG that is still read, see open_picture
SCALED_FORMATS = ("JPEG", "MPO")  # read at a smaller scale (draft); others are always read whole
FRAME_SIZE = 1280      # video stills
FRAME_COUNT = 6
LOOK_BACK = 1.0        # seconds before a still past the last frame in which that frame is looked for
JPEG_QUALITY = 85
TOOL_TIMEOUT = 60      # seconds per ffmpeg call
PROBE_TIMEOUT = 30     # seconds per ffprobe / "ffmpeg -version" call
TOOLS_AGAIN = 300.0    # seconds until ffmpeg that was found but did not run is looked for again
FRAMES_TIMEOUT = 180   # all stills of one local video together, without the time they waited in the background
REQUEST_REST = 1.0     # seconds after the last request until stills are made in the background again
PLAYING_REST = 5.0     # the same after a video was sent: the browser gets a long one piece by piece
TURN_LOOK = 0.25       # seconds between two looks whether it is the turn of these stills
STOP_LOOK = 0.1        # seconds between two looks whether a tool in the background has to end
MTP_BYTES_PER_SECOND = 35 * 1024 * 1024  # measured on a Samsung phone (M1)
MTP_IN_MEMORY = 64 * 1024 * 1024         # larger images are transferred into a temp file
SPACE_RESERVE = 512 * 1024 * 1024        # left free on the data drive after a transfer
DEVICE_WAIT = 0.5      # on-demand requests wait this long for the phone, then answer "busy"
FULL_WAIT = 10.0       # the same for a whole picture: its preview is being looked at meanwhile
SOURCES_TTL = 5.0      # seconds the list of connected sources is reused
SIZE_TTL = 5.0         # seconds the cache size is reused
LOOKUP_MISSES = 50     # see PreviewCache.lookup
WATCH_INTERVAL = 20.0  # seconds between two looks for plugged in sources (opens the phone for a moment)
UNPLUGGED_AFTER = 2    # looks in a row without a source: one can fail while the phone is busy
SOURCE_GONE = "source_disconnected"  # error codes of a run or job, translated by the UI
DEVICE_FAILED = "device_error"
INDEX_OUTDATED = "index_outdated"
FILE_MISSING = "file_missing"      # the indexed file is not there any more (an IndexOutdatedError, too)
DATA_DRIVE_FULL = "data_drive_full"
DEVICE_ERRORS = 20     # files in a row the phone fails to deliver: the run ends, it is not about the files
RETRY_AFTER = (60.0, 300.0, 900.0)   # seconds until such a run is tried again, then not before plugging in
WITNESSES = 3          # see PreviewRun.witnesses
NO_THUMBNAIL = "device has no thumbnail"              # reasons of remembered failures
UNREADABLE_THUMBNAIL = "device thumbnail not readable"
UNCHECKED_FAILURE = "device gives no thumbnail"       # of earlier versions, also when the phone was the problem
CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x4000
DB_FILE = "previews.sqlite"
TRANSFER_PREFIX = "transfer-"
TRANSFER_FILE = re.compile(re.escape(TRANSFER_PREFIX) + ".*", re.DOTALL)
PLAY_PREFIX = "play-"
PLAY_FILE = re.compile(  # see PreviewManager._kept_name
    re.escape(PLAY_PREFIX) + "[0-9a-f]{40}(?:" + "|".join(map(re.escape, sorted(MEDIA_VIDEO_EXTENSIONS))) + ")")
PLAY_KEPT = 2          # transferred videos that stay for watching them again
FULL_PREFIX = "full-"
FULL_FILE = re.compile(re.escape(FULL_PREFIX) + r"[0-9a-f]{40}\.jpg")
FULL_KEPT = 10         # the same for whole pictures
FULL_BYTES = 64 * 1024 * 1024  # room for one: FULL_SIZE x FULL_SIZE of pure noise take 48 MB
BROWSER_IMAGES = {     # sent as they are; what the Windows registry says about them may be anything
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif",
}
PART_FILE = re.compile(r"\.[0-9a-f]{40}\.[0-9a-f]{32}\.part")  # see PreviewCache.store
LOCK_PAUSES = (0.05, 0.1, 0.25, 0.6)  # seconds between five tries with a file another program has open
KEEP_PAUSES = (*LOCK_PAUSES, 2.0, 5.0)  # a virus scanner takes longer for a whole video, which took minutes to get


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
    """The file changed or vanished since it was indexed; ``reason`` "file_changed" or "file_missing"."""

    @property
    def code(self) -> str:
        """The error code for the page: FILE_MISSING if the file is not there any more, else INDEX_OUTDATED."""
        return FILE_MISSING if self.reason == FILE_MISSING else INDEX_OUTDATED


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


class NotTransferredError(PreviewError):
    """The video is on a phone and has to be transferred before it can be played."""


class OpenError(PreviewError):
    """Windows did not open a video: "not_found", "unsupported" or "open_failed"."""


class InsufficientSpaceError(PreviewError):
    """Not enough free space in the data folder for the transfer."""


class CacheLockedError(PreviewError):
    """The finished preview could not be put into the cache: another program keeps it open."""


class _Failed(Exception):
    """Generation of one preview failed; recorded so it is not retried."""


class _TimedOut(_Failed):
    """ffmpeg or ffprobe did not finish or start: the drive may be busy, which says little about the file."""


class ToolStopped(Exception):
    """A tool in the background was ended because something else goes first."""


class _NotNow(Exception):
    """The stills of a run end here: it was cancelled, or the tiles of another source go first."""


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


def run_tool(args: list[str], timeout: float,
             stop: Callable[[], bool] | None = None) -> subprocess.CompletedProcess | None:
    """Run ffmpeg/ffprobe without a shell or window; None on timeout or start failure.

    Like ``subprocess.run``, but the process also ends when the app is killed. With ``stop``
    it works in the background: with low priority, and only until ``stop()`` is true, which
    raises ToolStopped.
    """
    flags = CREATE_NO_WINDOW | (BELOW_NORMAL_PRIORITY_CLASS if stop is not None else 0)
    try:
        with child_job.tied(subprocess.Popen)(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=flags if os.name == "nt" else 0,
        ) as process:
            try:
                stdout, stderr = _output(process, timeout, stop)
            except (subprocess.TimeoutExpired, ToolStopped):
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


def _output(process: subprocess.Popen, timeout: float, stop: Callable[[], bool] | None) -> tuple[bytes, bytes]:
    if stop is None:
        return process.communicate(timeout=timeout)
    deadline = time.monotonic() + timeout
    while True:
        try:
            return process.communicate(timeout=max(min(STOP_LOOK, deadline - time.monotonic()), 0))
        except subprocess.TimeoutExpired:  # nothing is lost: the next call goes on
            if stop():
                raise ToolStopped from None
            if time.monotonic() >= deadline:
                raise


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


def last_frame_command(ffmpeg: str, source: str, seconds: float, size: int, output: str) -> list[str]:
    """Like frame_command, but the frame shown at ``seconds``: the last one of the LOOK_BACK seconds up to it.

    Each of them overwrites ``output`` (``-update 1``), so there is one even if ``seconds`` lies past the
    last frame: a time rounded up, or a short video whose sound goes on longer than its picture.
    """
    start = max(seconds - LOOK_BACK, 0.0)
    fit = f"scale=w='min(iw,{size})':h='min(ih,{size})':force_original_aspect_ratio=decrease"
    return [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file",
            "-ss", f"{start:.3f}", "-t", f"{seconds - start + 0.001:.3f}", "-i", source,
            "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", fit,
            "-c:v", "mjpeg", "-q:v", "3", "-f", "image2", "-update", "1", "-y", output]


def frame_times(duration: float, count: int = FRAME_COUNT) -> list[float]:
    """Evenly spread: at (i + 0.5) / count of the duration."""
    return [duration * (i + 0.5) / count for i in range(count)]


def tile_time(duration: float | None) -> float:
    """Where the tile of a video is taken: a little into it, past black intros."""
    return 0.0 if not duration else min(duration * 0.1, 5.0)


# ---------------------------------------------------------------- images
def render_image(source, size: int, output, keep_profile: bool = False, zoom: bool = False) -> None:
    """``source`` (path or file object) fitted into ``size`` x ``size``, upright, as JPEG.

    ``keep_profile``: with the colour profile of ``source``, if that still fits. Without it
    pictures in a larger colour space (Display P3) look paler.
    ``zoom``: the picture for zooming in, a JPEG is read at the scale of zoom_box.
    """
    try:
        with open_picture(source) as img:
            profile = _rgb_profile(img) if keep_profile else None
            img.draft("RGB", zoom_box(*img.size, size) if zoom else (size, size))  # JPEG: decode at a smaller scale
            img = ImageOps.exif_transpose(img)
            img.thumbnail((size, size))
            if img.mode in ("RGBA", "LA", "P", "PA"):
                img = img.convert("RGBA")
                flat = Image.new("RGB", img.size, (255, 255, 255))
                flat.paste(img, mask=img.getchannel("A"))
                img = flat
            elif img.mode != "RGB":
                img = img.convert("RGB")
            img.save(output, "JPEG", quality=JPEG_QUALITY, optimize=True, icc_profile=profile)
    except Image.UnidentifiedImageError:
        raise _Failed("unsupported_format") from None
    except (OSError, ValueError, Image.DecompressionBombError, SyntaxError) as exc:
        raise _Failed(f"unreadable: {type(exc).__name__}") from None


_PIXELS_LOCK = threading.Lock()


def open_picture(source) -> Image.Image:
    """``Image.open``, for a JPEG with Pillow's limit against decompression bombs raised to LARGEST_PICTURE
    (200-MP photos), never switched off. Above it, as for other formats above Pillow's own limit (they are
    read whole, not at a smaller scale), it stays an ``Image.DecompressionBombError``.

    The limit is global for all threads: it is raised under a lock and only while the header is read
    (``Image.open``, the only check for a JPEG). Images opened elsewhere at that moment meet the raised limit.
    """
    with _PIXELS_LOCK:
        before = Image.MAX_IMAGE_PIXELS
        if before is not None:
            Image.MAX_IMAGE_PIXELS = max(before, LARGEST_PICTURE // 2)  # Pillow fails above twice the value
        try:
            img = Image.open(source)
        finally:
            Image.MAX_IMAGE_PIXELS = before
    if before is not None and img.format not in SCALED_FORMATS and img.width * img.height > 2 * before:
        img.close()
        raise Image.DecompressionBombError(f"{img.format} of {img.width} x {img.height} pixels")
    return img


def zoom_box(width: int, height: int, size: int) -> tuple[int, int]:
    """What ``draft`` of a JPEG of ``width`` x ``height`` is given for the picture for zooming in.

    Pillow takes the scale (1/2, 1/4, 1/8) by the side that fits worst into the box: with a box of the
    shape of the picture, it is read at the smallest scale that still fills ``size``. If half the longer
    side is just short of ``size`` (at least NEAR_HALF of it), it is read at half scale and stays that
    small: 16320 x 12240 (200 MP) becomes 8160 x 6120, read whole it took over 2 GB. NEAR_HALF covers
    every 4:3 picture above Pillow's own limit (179 MP, longer side 15447 and more) and loses at most
    6 % of the longer side.
    """
    longest = max(width, height)
    if NEAR_HALF * size <= longest // 2 < size:
        return max(1, width // 2), max(1, height // 2)
    return max(1, width * size // longest), max(1, height * size // longest)


def _rgb_profile(img: Image.Image) -> bytes | None:
    """The colour profile of ``img`` if it also describes what becomes of it as RGB, not e.g. one for CMYK."""
    profile = img.info.get("icc_profile")
    fits = img.mode in ("RGB", "RGBA", "P", "PA") and profile and profile[16:20] == b"RGB "  # its header
    return profile if fits else None


# Kinds whose pictures are made differently than they once were: a new version is a new key, so the
# pictures made before are not sent any more (they go with the next clearing of the cache).
# "view" 2: with the colour profile, like the picture for zooming in that takes its place.
KIND_VERSIONS = {"view": 2}
# Before 1.3.1 there was no decoder for HEIC/HEIF: every tile and large view made of such a file failed and was
# remembered so, under its key. With the decoder these pictures get new keys and are made. The tile of one on a
# phone keeps its key: it is the phone's own thumbnail, which never needed the decoder, so the tiles it gave stay,
# and so do the failures the phone was the cause of. Pictures for zooming in are never remembered as failed.
HEIF_EXTENSIONS = (".heic", ".heif")
HEIF_KINDS = ("thumb", "view")


def cache_key(source_id: str, path: str, size: int, mtime: float | None, kind: str) -> str:
    """Content-dependent file name: a changed file (size or date) gets a new key."""
    fields = [source_id, path, size, mtime, kind]
    if kind in KIND_VERSIONS:
        fields.append(KIND_VERSIONS[kind])
    if _decoded_heif(source_id, path, kind):
        fields.append("heif")
    raw = json.dumps(fields)
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:40]


def _decoded_heif(source_id: str, path: str, kind: str) -> bool:
    """Is it a picture of a HEIC/HEIF file the decoder makes? Without one it stays as before, see HEIF_KINDS."""
    if not HEIF_DECODER or kind not in HEIF_KINDS or os.path.splitext(path)[1].lower() not in HEIF_EXTENSIONS:
        return False
    return kind != "thumb" or not source_id.startswith("mtp-")  # mtp-: a phone, see media_sources.MtpSource


# ---------------------------------------------------------------- cache
class PreviewCache:
    """``<data dir>/media/cache``: ``<key>.jpg`` files plus a small SQLite file
    with video durations and failed previews. ``tmp`` sits next to it."""

    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder)
        self.tmp = self.folder.parent / "tmp"
        self._lock = threading.Lock()
        self._kept_lock = threading.Lock()
        self._watched: list[str] = []  # names of kept videos and pictures, the one watched last at the end
        self._size: tuple[float, dict] | None = None
        self.retries = 0  # how often a file was tried again because another program had it open
        self.sleep = time.sleep
        self._healed = False  # see _heal
        self.changes = self.clears = 0  # new files and failures or a cleared cache; the latter only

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

    def lookup(self) -> Callable[[str], bool]:
        """:meth:`has` for many keys in a row: after some misses the folder is read in one go."""
        misses, keys = 0, None

        def has(key: str) -> bool:
            nonlocal misses, keys
            if keys is None and misses >= LOOKUP_MISSES:
                keys = self.keys()
            if key in keys if keys is not None else self.has(key):
                return True
            misses += 1
            return False

        return has

    def get(self, key: str) -> bytes | None:
        try:
            return self.path(key).read_bytes()
        except OSError:
            return None

    def ensure(self) -> None:
        for folder in (self.folder, self.tmp):
            folder.mkdir(parents=True, exist_ok=True)  # <data dir>/media/cache and /tmp only

    def _patiently(self, action, done=None, pauses=LOCK_PAUSES) -> None:
        """``action()``, again for about a second while another program has the file open.

        Virus scanners and the Windows search open new files for a moment
        (WinError 32). ``done()``: what the action is for is already there. ``pauses``:
        other ones between the tries.
        """
        for pause in (*pauses, None):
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
            self._changed()
        finally:
            self.discard(part)

    def _changed(self, cleared: bool = False) -> None:
        with self._lock:
            self.changes += 1
            self.clears += cleared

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

    # -- transferred videos, kept for playing, and whole pictures
    def kept(self, name: str, size: int, watched: bool = False) -> Path | None:
        """The kept video ``name``, None if there is none. ``watched``: it is being watched now."""
        path = self.tmp / name
        with self._kept_lock if watched else nullcontext():  # not between looking and removing in trim()
            try:
                st = os.stat(path)
            except OSError:
                return None
            if not stat.S_ISREG(st.st_mode) or st.st_size != size:
                return None
            if watched:
                self._note_watched(name)
        return path

    def kept_data(self, name: str) -> bytes | None:
        """The content of the kept picture ``name``, which is being looked at now; None if there is none."""
        data = None

        def read():
            nonlocal data
            with self._kept_lock:  # trim() cannot remove it meanwhile, nor keep() be in the way
                data = (self.tmp / name).read_bytes()
                self._note_watched(name)

        try:
            self._patiently(read)
        except OSError:
            return None
        return data

    def _note_watched(self, name: str) -> None:
        self._watched = [n for n in self._watched if n != name] + [name]

    def keep(self, temp: Path, name: str, title: str, files: re.Pattern = PLAY_FILE, count: int = PLAY_KEPT) -> Path:
        """A complete transfer becomes the kept video ``name``. ``title`` is the file as shown in the log.

        ``files``, ``count``: which kind of kept file it is, and how many of them stay, see :meth:`trim`.
        """
        path = self.tmp / name

        def move():
            with self._kept_lock:
                os.replace(temp, path)  # both in <data dir>/media/tmp
                self._note_watched(name)

        try:
            self._patiently(move, pauses=KEEP_PAUSES)
        except PermissionError as exc:
            log.warning("transfer of %s not saved: cache_locked (WinError %s)", one_line(title),
                        getattr(exc, "winerror", None))
            raise CacheLockedError("cache_locked") from None
        self.trim(count, files)
        return path

    def trim(self, count: int, files: re.Pattern = PLAY_FILE) -> None:
        """Remove all kept videos but the ``count`` watched last, also those of an earlier start.

        One that is open in a player stays; the next time tries again. With FULL_FILE the same
        for whole pictures. Neither kind counts for the other.
        """
        with self._kept_lock:
            try:
                names = [name for name in os.listdir(self.tmp) if files.fullmatch(name)]
            except OSError:
                names = []
            self._watched = [name for name in self._watched if name in names or not files.fullmatch(name)]
            names.sort(key=lambda name: self._watched.index(name) if name in self._watched else -1)
            for name in names[:max(len(names) - count, 0)]:
                try:
                    os.remove(self.tmp / name)  # own file in <data dir>/media/tmp
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    log.info("%s stays for now: in use (WinError %s)", name, getattr(exc, "winerror", None))
            self._size = None

    def discard_leftovers(self) -> None:
        """Temp files a crashed run or another program left behind, and the kept videos and pictures."""
        self.trim(0)
        self.trim(0, FULL_FILE)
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
        self._changed(cleared=True)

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
                if not self._healed:
                    self._heal(db)
                yield db
                db.commit()
            finally:
                db.close()

    def _heal(self, db: sqlite3.Connection) -> None:
        """Forget the failures earlier versions recorded without checking the phone, once and
        when the database is needed anyway: these files are tried again."""
        self._healed = True
        try:
            if db.execute("SELECT 1 FROM failures WHERE reason = ? LIMIT 1", (UNCHECKED_FAILURE,)).fetchone():
                count = db.execute("DELETE FROM failures WHERE reason = ?", (UNCHECKED_FAILURE,)).rowcount
                db.commit()
                log.info("%d files without a preview from the phone will be tried again", count)
        except sqlite3.OperationalError:  # in use by another program: the next start tries again
            db.rollback()
            log.warning("could not remove unchecked preview failures", exc_info=True)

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
        self._changed()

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


class PhoneSession:
    """A phone opened read-only for one request or a whole run (context manager).

    ``listed``: find files in the listing of their folder, which is best for many
    of them, instead of trying the object id from the index first. ``witnesses``:
    see :meth:`PreviewRun.witnesses`.
    """

    def __init__(self, source, listed: bool = False, witnesses=None) -> None:
        self.source, self.listed, self.witnesses = source, listed, witnesses
        self.dev = None
        self._opened = ExitStack()

    def __enter__(self) -> "PhoneSession":
        self.dev = self._opened.enter_context(self.source.open())
        return self

    def __exit__(self, *_exc) -> None:
        self.dev = None
        try:
            self._opened.close()
        except Exception:  # noqa: BLE001 - an unplugged phone cannot be closed either
            log.debug("closing %s failed", one_line(self.source.name), exc_info=True)

    def reopen(self) -> None:
        """A fresh session instead of one that may have stopped working; SourceGoneError if unplugged."""
        self.__exit__()
        try:
            self.__enter__()
        except Exception:  # noqa: BLE001 - COM errors
            raise SourceGoneError(SOURCE_GONE) from None


# ---------------------------------------------------------------- background run
class Activity:
    """Counts something stills in the background have to wait for (context manager, from any thread)."""

    def __init__(self, rest: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.rest, self.clock = rest, clock
        self.count = 0
        self._ended = -math.inf
        self._lock = threading.Lock()

    def __enter__(self) -> None:
        with self._lock:
            self.count += 1

    def __exit__(self, *_exc) -> None:
        with self._lock:
            self.count -= 1
            self._ended = self.clock()

    @property
    def busy(self) -> bool:
        """Going on, or over for less than ``rest`` seconds."""
        with self._lock:
            return self.count > 0 or self.clock() - self._ended < self.rest


class PreviewRun:
    """Tiles for all media files of one source, in folder order, then the stills of its videos if it is local.

    The counts without ``stills`` in their name are those of the tiles.
    """

    def __init__(self, manager: "PreviewManager", source, entries: list[dict]) -> None:
        self.manager = manager
        self.source = source
        self.entries = entries
        self.videos = [e for e in entries if e["kind"] == "video"] if manager._makes_stills(source.type) else []
        self.state = "pending"  # pending | running | done | cancelled | error | interrupted (goes on by itself)
        self.stage = "tiles"    # tiles | stills
        self.waiting: str | None = None  # for what the stills wait: None | request | playing | transfer
        self.error_message: str | None = None
        self.total = len(entries)
        self.done = self.made = self.errors = 0
        self.no_preview = 0  # files known to have none (this run does not try them again, or just found out)
        self.stills_done = self.stills_made = self.stills_errors = 0  # videos; errors: the next run tries them again
        self.stills_none = 0  # videos that give none
        self.current = ""
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self._cancel = threading.Event()

    @property
    def finished(self) -> bool:
        return self.state in ("done", "cancelled", "error", "interrupted")

    @property
    def cancelling(self) -> bool:
        return self._cancel.is_set()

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
                with PhoneSession(self.source, listed=True, witnesses=self.witnesses) as phone:
                    opened = True
                    outcome = self._loop(phone)
            else:
                outcome = self._loop(None)
                if outcome == "done" and self.videos:
                    outcome = self._stills()
        except Exception as exc:  # noqa: BLE001 - reported in the status
            log.warning("preview run: %s could not be opened", one_line(self.source.name), exc_info=True)
            outcome = "error"
            message = (str(exc) or type(exc).__name__) if opened else SOURCE_GONE
        if outcome in (SOURCE_GONE, DEVICE_FAILED, DATA_DRIVE_FULL):
            outcome, message = "error", outcome
        self.error_message = message
        self.finished_at = time.time()
        log.info("previews of %s (%s): %s, %d of %d files, %d made, %d errors, %d without preview,"
                 " %d retries of locked files",
                 one_line(self.source.name), self.source.id, one_line(f"{outcome} ({message})" if message else outcome),
                 self.done, self.total, self.made, self.errors, self.no_preview,
                 self.manager.cache.retries - retries)
        if self.videos:
            log.info("stills of %s (%s): %d of %d videos, %d made, %d errors, %d without stills",
                     one_line(self.source.name), self.source.id, self.stills_done, len(self.videos),
                     self.stills_made, self.stills_errors, self.stills_none)
        self.manager._ended(self, outcome)

    def _loop(self, phone: PhoneSession | None) -> str:
        """"done", "cancelled", SOURCE_GONE or DEVICE_FAILED. Errors of single files never
        end the run, only a source that is known to be disconnected or a phone that does
        not deliver anything for many files in a row."""
        failing = 0
        for entry in self.entries:
            if self._cancel.is_set():
                return "cancelled"
            self.current = entry["path"]
            try:
                result = self.manager._ensure_thumb(self.source, Item(self.source.id, entry), phone, self._cancel)
                if result == "made":
                    self.made += 1
                    failing = 0
                elif result == "failed":
                    self.no_preview += 1
            except SourceGoneError:
                return SOURCE_GONE
            except NoPreviewError:
                self.errors += 1
                self.no_preview += 1
                failing = 0
            except DeviceError:
                self.errors += 1
                failing += 1
            except PreviewError:
                self.errors += 1
            except Exception:  # noqa: BLE001 - counted, the next file may work
                log.info("tile of %s failed", one_line(entry["path"]), exc_info=True)
                self.errors += 1
            self.done += 1
            if failing >= DEVICE_ERRORS and not self._cancel.is_set():
                return DEVICE_FAILED
        return "cancelled" if self._cancel.is_set() else "done"

    def _stills(self) -> str:
        """The second stage. Also "interrupted", or DATA_DRIVE_FULL."""
        self.stage = "stills"
        for entry in self.videos:
            if self._cancel.is_set():
                return "cancelled"
            self.current = entry["path"]
            try:
                result = self.manager._ensure_frames(self.source, Item(self.source.id, entry), self)
                if result == "made":
                    self.stills_made += 1
                elif result == "failed":
                    self.stills_none += 1
            except _NotNow:
                return "cancelled" if self._cancel.is_set() else "interrupted"
            except SourceGoneError:
                return SOURCE_GONE
            except InsufficientSpaceError:
                return DATA_DRIVE_FULL
            except (PreviewError, _TimedOut) as exc:
                log.info("no stills of %s for now: %s", one_line(entry["path"]), one_line(exc))
                self.stills_errors += 1
            except Exception:  # noqa: BLE001 - counted, the next video may work
                log.info("stills of %s failed", one_line(entry["path"]), exc_info=True)
                self.stills_errors += 1
            self.stills_done += 1
        return "cancelled" if self._cancel.is_set() else "done"

    def turn(self) -> float:
        """Before every look into a video for its stills: waits as long as something else goes
        first, and returns the seconds it took. _NotNow if the run has to end."""
        since = time.monotonic()
        try:
            while not self._cancel.is_set() and not self.manager._tiles_wait():
                self.waiting = self.manager._goes_first()
                if self.waiting is None:
                    return time.monotonic() - since
                self._cancel.wait(TURN_LOOK)
        finally:
            self.waiting = None
        raise _NotNow

    def witnesses(self) -> tuple[list[Item], list[Item]]:
        """Files that may show that the phone delivers previews, while it has not delivered
        any: (later files of this run, files that already have a tile), a few of each."""
        cached, failed = self.manager.cache.keys(), self.manager.cache.failures()
        missing, made = [], []
        for number, entry in enumerate(self.entries):
            item = Item(self.source.id, entry)
            key = item.key("thumb")
            if key in cached:
                made.append(item)
            elif number > self.done and key not in failed:
                missing.append(item)
        picked = [[items[len(items) * (2 * i + 1) // (2 * WITNESSES)] for i in range(min(WITNESSES, len(items)))]
                  for items in (missing, made)]  # spread evenly
        return picked[0], picked[1]

    def status(self) -> dict:
        return {
            "state": self.state, "error": self.error_message, "source": self.source.id,
            "done": self.done, "total": self.total, "made": self.made, "errors": self.errors,
            "no_preview": self.no_preview,
            "stage": self.stage, "waiting": self.waiting,
            "stills_done": self.stills_done, "stills_total": len(self.videos),
            "stills_errors": self.stills_errors, "stills_none": self.stills_none,
            "current": self.current, "started_at": self.started_at, "finished_at": self.finished_at,
        }


# ---------------------------------------------------------------- MTP stills and playing
class FramesJob:
    """Transfers one MTP video (or its ``lrv``) into ``<data>/media/tmp`` and renders the stills.

    The whole video stays there for playing (see :meth:`PreviewCache.keep`). An LRV and
    whatever is incomplete is deleted again - also on error/cancel. ``playing``: the job was
    started to watch the video, so it is a success without stills as well.
    """

    def __init__(self, manager: "PreviewManager", source, item: Item, lrv: bool, size: int,
                 suffix: str, playing: bool = False) -> None:
        self.manager, self.source, self.item = manager, source, item
        self.lrv, self.total, self.suffix, self.playing = lrv, size, suffix, playing
        self.play = not lrv and _is_playable(item)  # the video can be played when it was transferred
        self.state = "pending"  # pending | transferring | rendering | done | cancelled | error
        self.error_message: str | None = None
        self.bytes = 0
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self._cancel = threading.Event()

    @property
    def finished(self) -> bool:
        return self.state in ("done", "cancelled", "error")

    @property
    def cancelling(self) -> bool:
        return self._cancel.is_set()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        self.started_at = time.time()
        cache = self.manager.cache
        target = None
        try:
            if not self.playing and self.manager._frames_cached(self.item):
                self.state = "done"
                return
            video = self.manager._kept_video(self.item)
            if video is None:
                self.manager._check_space(self.total)
                video = target = cache.temp_file(self.suffix)
                self.state = "transferring"
                if not self._transfer(target):
                    self.state = "cancelled"
                    return
                if self.play:
                    video = cache.keep(target, self.manager._kept_name(self.item), self.item.path)
            else:
                self.bytes = self.total
            self.state = "rendering"
            try:
                if not self.manager._frames_cached(self.item):
                    self.manager._render_frames(self.item, str(video), self._cancel)
            except Exception as exc:  # noqa: BLE001 - the video can be watched all the same
                if not self.playing:
                    raise
                log.warning("no stills of %s: %s", one_line(self.item.path), one_line(exc))
            self.state = "cancelled" if self._cancel.is_set() else "done"
        except Exception as exc:  # noqa: BLE001 - reported in the status
            if not isinstance(exc, CacheLockedError):  # PreviewCache has logged that one
                log.warning("stills of %s failed", one_line(self.item.path), exc_info=True)
            self.state = "error"
            self.error_message = (exc.code if isinstance(exc, IndexOutdatedError)
                                  else getattr(exc, "reason", "") or str(exc) or type(exc).__name__)
        finally:
            if target is not None:
                cache.discard(target)
            self.finished_at = time.time()

    def _transfer(self, target: Path) -> bool:
        """The whole file into ``target``; False if cancelled meanwhile."""
        if self.source is None:
            raise SourceGoneError(SOURCE_GONE)
        with self.manager._device(self.source, None, self.item.path) as phone:
            found = self.manager._locate(phone, self.item)
            if self.lrv:
                found = self.manager._beside(phone, self.item, self.item.entry["lrv"])
                if found is None:
                    raise IndexOutdatedError(FILE_MISSING)
            with open(target, "xb") as out, closing(phone.dev.read(found.id)) as blocks:
                for block in blocks:
                    if self._cancel.is_set():
                        return False
                    out.write(block)
                    self.bytes += len(block)
        if self._cancel.is_set():
            return False
        if not self.lrv and self.bytes != self.total:
            log.warning("%s: %d of %d bytes received", one_line(self.item.path), self.bytes, self.total)
            raise DeviceError(DEVICE_FAILED)
        return True

    def status(self) -> dict:
        return {
            "state": self.state, "error": self.error_message, "source": self.item.source_id,
            "path": self.item.path, "bytes": self.bytes, "total": self.total,
            "play": self.play, "playable": self.play and self.manager._kept_video(self.item) is not None,
            "started_at": self.started_at, "finished_at": self.finished_at,
        }


# ---------------------------------------------------------------- manager
def _is_playable(item: Item) -> bool:
    """The extension decides, whatever kind an index of an earlier version says."""
    return item.entry["kind"] == "video" and _extension(item) in MEDIA_VIDEO_EXTENSIONS


def _extension(item: Item) -> str:
    return os.path.splitext(item.entry["name"])[1].lower()


def _estimate(size: int) -> float:
    """Seconds a transfer from a phone will take."""
    return round(size / MTP_BYTES_PER_SECOND, 1)


def _on_request(method):
    """For what is being looked at right now: stills in the background wait."""
    @functools.wraps(method)
    def counted(self, *args, **kwargs):
        with self.requests:
            return method(self, *args, **kwargs)
    return counted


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
        self._tools_lock = threading.Lock()  # one look for ffmpeg at a time, see tools
        self._tools_due = math.inf           # when to look for it again: given tools stay as they are
        self._tools_looking = False          # in the background right now
        self._run_tool = runner or run_tool
        self.run: PreviewRun | None = None
        self.job: FramesJob | None = None
        self.pending: list[str] = []
        self._tiled: set[str] = set()         # those of them that only lack stills: the others go first
        self.requests = Activity(REQUEST_REST)
        self.playing = Activity(PLAYING_REST)  # videos being sent, see media_api.VideoResponse
        self._lock = threading.RLock()
        self._sources: tuple[float, dict] = (-1e9, {})
        self._stop: threading.Event | None = None  # of the watcher
        self._resumed: set[str] = set()       # had their run since they were plugged in (or the app started)
        self._declined: set[str] = set()      # cancelled by the user: no run on its own until the next start
        self._absent: dict[str, int] = {}     # resumed sources: looks in a row without them
        self._cleared = False                 # the cache was emptied: do not fill it again at once
        self._epoch = 0                       # changes whenever the user or a run changes the situation
        self._retries: dict[str, tuple[int, float | None]] = {}  # after DEVICE_FAILED: (how many so far, next one)
        self.clock = time.monotonic
        self._open: dict[str, tuple] = {}     # source id -> what open_previews() found out last
        self._open_lock = threading.Lock()
        self._making: set[str] = set()        # keys of the whole pictures being made, see _alone
        self._made = threading.Condition()
        self._phone_files: dict[str, PhoneFiles] = {}
        self._delivered: dict[str, dict[str, Item]] = {}  # source id -> kind -> last file a phone gave a thumbnail of
        media.previews = self
        media.on_indexed = self._indexed
        self.cache.discard_leftovers()

    # -- helpers
    @property
    def tools(self) -> Tools:
        """ffmpeg and ffprobe, looked for when they are first needed. Once found, they stay.

        ffmpeg that was found but did not run ("-version" failed or took longer than
        PROBE_TIMEOUT: a busy drive or a virus scanner, perhaps) is looked for again
        TOOLS_AGAIN seconds later, in the background, so that nobody waits for it. If
        there is no ffmpeg at all, it is not looked for again until the next start.
        """
        with self._tools_lock:  # not the lock of the previews: the look may take PROBE_TIMEOUT
            if self._tools is None:  # the first look: whoever needs ffmpeg waits for it
                self._tools, self._tools_due = self._look_for_tools()
            elif not self._tools_looking and self.clock() >= self._tools_due:
                self._tools_looking = True
                threading.Thread(target=self._look_again, daemon=True, name="sizeseeker-ffmpeg").start()
            return self._tools

    def _look_for_tools(self) -> tuple[Tools, float]:
        """find_tools(), and when to look again: never, unless it found ffmpeg that did not run."""
        asked = []

        def version(ffmpeg: str):
            asked.append(ffmpeg)
            return ffmpeg_version(ffmpeg)

        tools = find_tools(version=version)
        return tools, (self.clock() + TOOLS_AGAIN if asked and not tools.available else math.inf)

    def _look_again(self) -> None:
        """The look for ffmpeg in the background, see :attr:`tools`."""
        tools, due = self._tools, self.clock() + TOOLS_AGAIN
        try:
            tools, due = self._look_for_tools()
        except Exception:  # noqa: BLE001 - the next look may work
            log.warning("could not look for ffmpeg", exc_info=True)
        with self._tools_lock:
            self._tools, self._tools_due, self._tools_looking = tools, due, False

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
        """A PhoneSession with the WPD lock held throughout. ``path``: what for (log)."""
        if wait is None:
            wpd.LOCK.acquire()
        elif not wpd.LOCK.acquire(timeout=wait):
            raise DeviceBusyError("device_busy")
        try:
            with PhoneSession(source) as phone:
                yield phone
        except (PreviewError, _Failed):
            raise
        except Exception as exc:  # noqa: BLE001 - COM errors of a locked or unplugged phone
            log.info("device access for %s failed", one_line(path), exc_info=True)
            raise DeviceError(DEVICE_FAILED) from exc
        finally:
            wpd.LOCK.release()

    def _files(self, source_id: str) -> PhoneFiles:
        return self._phone_files.setdefault(source_id, PhoneFiles())  # without _lock: the WPD lock is held here

    def _locate(self, phone: PhoneSession, item: Item):
        """The wpd.ObjectInfo of an indexed file in this session, checked against the index.

        The only way to an object id, together with :meth:`_beside`. IndexOutdatedError if the
        phone has no such file any more.
        """
        entry = item.entry
        try:
            return self._files(item.source_id).find(phone.dev, item.path, entry["size"], entry["mtime"],
                                                    None if phone.listed else entry["object_id"])
        except NotOnPhoneError as exc:
            raise IndexOutdatedError(str(exc)) from None

    def _beside(self, phone: PhoneSession, item: Item, name: str):
        """The wpd.ObjectInfo of the THM or LRV next to an indexed file, None if there is none."""
        return self._files(item.source_id).beside(phone.dev, item.path, item.entry["size"], item.entry["mtime"], name)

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
            raise IndexOutdatedError(FILE_MISSING) from None
        mtime = entry["mtime"]
        if st.st_size != entry["size"] or (mtime is not None and abs(st.st_mtime - mtime) > 0.001):
            raise IndexOutdatedError("file_changed")

    @staticmethod
    @contextmanager
    def _unless_gone(source):
        """A local file that is not as indexed, while its whole drive or folder is gone: SourceGoneError,
        as for a source that is known to be disconnected. Not a missing file."""
        try:
            yield
        except IndexOutdatedError:
            if not os.path.isdir(source.path):
                raise SourceGoneError(SOURCE_GONE) from None
            raise

    def _check_space(self, size: int) -> None:
        """InsufficientSpaceError if a transfer does not fit, even without the kept pictures and then
        the videos kept for playing."""
        self.cache.ensure()
        for step in (None, *((count, FULL_FILE) for count in range(FULL_KEPT - 1, -1, -1)),
                     *((count, PLAY_FILE) for count in range(PLAY_KEPT - 1, -1, -1))):
            if step is not None:
                self.cache.trim(*step)
            if shutil.disk_usage(self.cache.tmp).free >= size + SPACE_RESERVE:
                return
        raise InsufficientSpaceError("insufficient_space")

    # -- ffmpeg
    def _tool(self, args: list[str], timeout: float, run: PreviewRun | None):
        """``run``: in the background for its stills, until a transfer needs the drive and the originals."""
        if run is None or self._run_tool is not run_tool:
            return self._run_tool(args, timeout)
        return run_tool(args, timeout, lambda: run.cancelling or self._transferring())

    def _probe(self, source: str, run: PreviewRun | None = None) -> float | None:
        """The duration, None if ffprobe finds none."""
        result = self._tool(probe_command(self.tools.ffprobe, source), PROBE_TIMEOUT, run)
        if result is None:
            raise _TimedOut("ffprobe timed out")
        if result.returncode != 0:
            return None
        try:
            seconds = float(result.stdout.decode("ascii", "replace").strip().splitlines()[0])
        except (ValueError, IndexError):
            return None
        return seconds if math.isfinite(seconds) and seconds > 0 else None

    def _frame(self, item: Item, kind: str, source: str, seconds: float, size: int,
               timeout: float = TOOL_TIMEOUT, run: PreviewRun | None = None, command=frame_command) -> None:
        tools = self.tools

        def render(output):
            result = self._tool(command(tools.ffmpeg, source, seconds, size, output), timeout, run)
            if result is None:
                raise _TimedOut("ffmpeg timed out")
            if result.returncode != 0:
                tail = result.stderr.decode("utf-8", "replace").strip()[-300:]
                log.info("ffmpeg failed for %s (%s): %s", one_line(item.path), result.returncode, one_line(tail))
                raise _Failed(f"ffmpeg exit {result.returncode}")

        self.cache.store(item.key(kind), render, item.path)

    def _render_frames(self, item: Item, source: str, cancel: threading.Event | None = None,
                       run: PreviewRun | None = None) -> float:
        """The six stills of ``source`` into the cache; returns the duration. ``run``: in the
        background for this run, which may have to wait before each of them."""
        if not self.tools.available:
            raise FfmpegMissingError("ffmpeg_missing")
        deadline = time.monotonic() + FRAMES_TIMEOUT
        duration = self._probe(source, run)
        if duration is None:
            raise _Failed("no duration")
        self.cache.set_duration(item.key("media"), duration)
        for i, seconds in enumerate(frame_times(duration)):
            if cancel is not None and cancel.is_set():
                break
            if run is not None:
                deadline += run.turn()
            if self.cache.has(item.key(f"frame-{i}")):  # perhaps made for a request meanwhile
                continue
            left = deadline - time.monotonic()
            if left <= 0:
                raise _TimedOut("timed out")
            try:
                self._frame(item, f"frame-{i}", source, seconds, FRAME_SIZE, min(TOOL_TIMEOUT, left), run)
            except _TimedOut:
                raise
            except _Failed:
                # Nothing at ``seconds``: it can lie past the last frame (see last_frame_command). Then the
                # frame shown at that time; only then, so that the stills of all other videos stay as they are.
                left = deadline - time.monotonic()
                if left <= 0:
                    raise
                self._frame(item, f"frame-{i}", source, seconds, FRAME_SIZE, min(TOOL_TIMEOUT, left), run,
                            last_frame_command)
        return duration

    # -- stills in the background
    def _makes_stills(self, source_type: str | None) -> bool:
        """Not for phones: each video would have to be transferred."""
        return source_type != "mtp" and self.tools.available

    def _transferring(self) -> bool:
        """Files are being copied or originals deleted (media_transfer.TransferManager, only looked at)."""
        run = getattr(getattr(self.media, "transfers", None), "run", None)
        deletion = getattr(run, "deletion", None)
        return any(job is not None and not job.finished for job in (run, deletion))

    def _goes_first(self) -> str | None:
        """What stills in the background have to wait for right now."""
        if self._transferring():
            return "transfer"
        if self.playing.busy:
            return "playing"
        return "request" if self.requests.busy else None

    def _tiles_wait(self) -> bool:
        """Is there a source in the queue that does not have its tiles yet?"""
        with self._lock:
            return any(source_id not in self._tiled for source_id in self.pending)

    def _ensure_frames(self, source, item: Item, run: PreviewRun) -> str:
        """Make the stills of a local video: "made", unless they are "cached" or known to have "failed".

        Only what is the fault of the video is remembered, under a key of its own: requests
        (:meth:`frames`) try it all the same.
        """
        if self._frames_cached(item):
            return "cached"
        key = item.key("frames")
        if self.cache.failure(key) is not None:
            return "failed"
        while True:
            run.turn()
            self._check_reserve()
            try:
                self._render_frames(item, self._stills_source(source, item), run=run)
                return "made"
            except ToolStopped:  # once more after the transfer, with the stills that are left
                continue
            except (_Failed, IndexOutdatedError, OSError) as exc:
                if not os.path.isdir(source.path):  # drive or folder unplugged
                    raise SourceGoneError(SOURCE_GONE) from None
                if isinstance(exc, _TimedOut) or not isinstance(exc, _Failed):
                    raise
                self._check_reserve()
                self._check_unchanged(self._local_path(source, item), item.entry)
                self.cache.set_failure(key, str(exc))
                return "failed"

    def _check_reserve(self) -> None:
        """InsufficientSpaceError rather than filling the drive with stills nobody asked for."""
        self.cache.ensure()
        if shutil.disk_usage(self.cache.folder).free < SPACE_RESERVE:
            raise InsufficientSpaceError(DATA_DRIVE_FULL)

    def _stills_source(self, source, item: Item) -> str:
        """The file the stills of a local video are made from: its LRV if there is one."""
        video = self._local_path(source, item)
        self._check_unchanged(video, item.entry)
        lrv = self._local_path(source, item, item.entry["lrv"]) if item.entry["lrv"] else None
        return lrv if lrv and os.path.isfile(lrv) else video

    # -- tiles
    def _ensure_thumb(self, source, item: Item, phone: PhoneSession | None = None,
                      cancel: threading.Event | None = None) -> str:
        """Make the tile: "made", unless it is "cached", known to have "failed" or "cancelled"."""
        key = item.key("thumb")
        if self.cache.has(key):
            return "cached"
        if self.cache.failure(key) is not None:
            return "failed"
        try:
            if source.type == "mtp":
                if phone is not None:
                    while not wpd.LOCK.acquire(timeout=0.5):  # a transfer may hold the phone
                        if cancel is not None and cancel.is_set():
                            return "cancelled"
                    try:
                        self._mtp_thumb(phone, item)
                    finally:
                        wpd.LOCK.release()
                else:
                    with self._device(source, DEVICE_WAIT, item.path) as opened:
                        self._mtp_thumb(opened, item)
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
        return "made"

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
            try:
                duration = self._probe(lrv if lrv and os.path.isfile(lrv) else path)
            except _TimedOut:
                pass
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

    def _read_phone(self, phone: PhoneSession, item: Item, path: str, read):
        """``read()``, which looks the file up and reads it in ``phone.dev``.

        If that raises, it is tried again in a fresh session, which stays the one of
        ``phone``. If it fails again, the question is whose fault it is:

        * the phone cannot be opened any more: SourceGoneError;
        * it delivers the thumbnail of another file right now, but this one still not:
          _Failed, so the file is remembered (phones answer E_FAIL for images without
          a thumbnail);
        * anything else: DeviceError. The phone may be in trouble, locked or busy, which
          says nothing about the file.

        ``path`` is the file as shown in the log.
        """
        try:
            return read()
        except IndexOutdatedError:
            raise
        except Exception as exc:  # noqa: BLE001 - COM errors
            log.debug("device read failed, trying a fresh session: %s", exc)
        phone.reopen()
        try:
            return read()
        except IndexOutdatedError:
            raise
        except Exception as exc:  # noqa: BLE001
            failure = exc
        delivers = self._delivers(phone, item)
        if delivers:
            try:
                return read()  # the phone may have recovered just before the counter-check
            except IndexOutdatedError:
                raise
            except Exception as exc:  # noqa: BLE001
                failure = exc
        else:
            phone.reopen()  # still connected?
        code = wpd.hresult(failure)
        if code in wpd.UNREADABLE_OBJECT:
            log.info("no preview from the device for %s (0x%08X)", one_line(path), code)
        elif isinstance(failure, PhoneListingError):
            log.info("no preview from the device for %s (%s)", one_line(path), failure)
        else:
            log.info("no preview from the device for %s", one_line(path), exc_info=failure)
        if not delivers:
            raise DeviceError(DEVICE_FAILED)
        raise _Failed(UNREADABLE_THUMBNAIL)

    def _delivers(self, phone: PhoneSession, item: Item) -> bool:
        """Counter-check: does the phone deliver the thumbnail of another file right now?

        That is one it delivered before, of the same kind if possible. A run that has none
        yet may find one among its witnesses: it could begin with many files without a
        thumbnail. Their folders are only listed if the run has to list them anyway.
        """
        delivered = self._delivered.setdefault(item.source_id, {})
        kind = item.entry["kind"] if item.entry["kind"] in delivered else next(iter(delivered), None)
        if kind is not None:
            later, made = [delivered[kind]], []
        elif phone.witnesses is not None:
            later, made = phone.witnesses()
        else:
            return False
        files = self._files(item.source_id)
        for other in later + made:
            entry = other.entry
            try:
                found = self._locate(phone, other) if other in later else files.recall(
                    phone.dev, other.path, entry["size"], entry["mtime"], entry["object_id"])
                if found is not None and phone.dev.thumbnail(found.id):
                    delivered[entry["kind"]] = other
                    return True
            except IndexOutdatedError:
                if kind is not None:
                    del delivered[kind]  # deleted meanwhile: the next one delivered takes its place
            except Exception as exc:  # noqa: BLE001 - COM errors
                log.debug("counter-check with %s failed: %s", one_line(other.path), exc)
        return False

    def _mtp_thumb(self, phone: PhoneSession, item: Item) -> None:
        """Tile from the THM file or the device's thumbnail resource - never the whole file."""
        entry = item.entry
        key = item.key("thumb")
        seconds = None

        def locate():
            nonlocal seconds
            found = self._locate(phone, item)
            if entry["kind"] == "video" and seconds is None:
                seconds = phone.dev.duration(found.id)
            return found

        def read_thm():
            locate()
            thm = self._beside(phone, item, entry["thm"])
            if thm is None:
                return None
            with closing(phone.dev.read(thm.id, limit=MTP_IN_MEMORY)) as blocks:
                return b"".join(blocks)

        def read_thumbnail():
            data = phone.dev.thumbnail(locate().id)
            if data is not None and not data:
                raise OSError("empty thumbnail")
            return data

        def store(data):
            self.cache.store(key, lambda out: render_image(io.BytesIO(data), THUMB_SIZE, out), item.path)

        thm_unread = False
        try:
            if entry["kind"] == "video" and entry["thm"]:
                try:
                    data = self._read_phone(phone, item, item.path.removesuffix(entry["name"]) + entry["thm"], read_thm)
                    if data is not None:
                        store(data)
                        return
                except _Failed:
                    pass
                except DeviceError:
                    thm_unread = True
                log.info("unusable THM next to %s", one_line(item.path))
            data = self._read_phone(phone, item, item.path, read_thumbnail)
            if data is None:
                log.info("no preview from the device for %s (no_thumbnail)", one_line(item.path))
                raise _Failed(NO_THUMBNAIL)
            try:
                store(data)
            except _Failed:
                if not self._delivers(phone, item):  # no image at all: the phone may be in trouble
                    raise DeviceError(DEVICE_FAILED) from None
                raise
            self._delivered.setdefault(item.source_id, {})[entry["kind"]] = item
        except _Failed:
            if thm_unread:  # the THM may still give a tile another time
                raise DeviceError(DEVICE_FAILED) from None
            raise
        finally:
            if seconds:
                self.cache.set_duration(item.key("media"), seconds)

    # -- public: single previews
    @_on_request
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

    @_on_request
    def folder_cover(self, source_id: str, folder: str) -> tuple[str, bytes]:
        """(cache key, JPEG) of any tile from ``folder`` or below that is in the cache.

        Only ever reads the index and the cache: no preview is made, neither the source
        nor a device is asked for anything. NotCachedError if there is none.
        """
        has = self.cache.lookup()
        found = []

        def wanted(path: str, size: int, mtime: float | None) -> bool:
            key = cache_key(source_id, path, size, mtime, "thumb")
            data = self.cache.get(key) if has(key) else None  # may be gone by now
            if data is not None:
                found.append((key, data))
            return data is not None

        self.media.first_file(source_id, folder, wanted)
        if not found:
            raise NotCachedError("not_cached")
        return found[0]

    @_on_request
    def view(self, source_id: str, path: str) -> tuple[str, bytes]:
        """(cache key, JPEG) of an image scaled to at most VIEW_SIZE pixels, with its colour profile."""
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
                with self._unless_gone(source):
                    self._check_unchanged(path_, item.entry)
                self.cache.store(key, lambda out: render_image(path_, VIEW_SIZE, out, keep_profile=True), item.path)
        except _Failed as exc:
            self.cache.set_failure(key, str(exc))
            raise NoPreviewError(str(exc)) from None
        data = self.cache.get(key)
        if data is None:
            raise NoPreviewError("not made")
        return key, data

    def _mtp_view(self, source, item: Item, key: str) -> None:
        self._mtp_picture(source, item, DEVICE_WAIT, lambda picture: self.cache.store(
            key, lambda out: render_image(picture, VIEW_SIZE, out, keep_profile=True), item.path))

    def _mtp_picture(self, source, item: Item, wait: float, render) -> None:
        """``render(picture)`` with an image as it was transferred from a phone, a file object or a path.

        ``wait``: seconds until a busy phone is a DeviceBusyError.
        """
        size = item.entry["size"]

        def use(picture, received: int) -> None:
            try:
                render(picture)
            except _Failed:
                if received != size:  # the transfer broke off: says nothing about the file
                    raise DeviceError(DEVICE_FAILED) from None
                raise

        if size <= MTP_IN_MEMORY:
            with self._device(source, wait, item.path) as phone:
                found = self._locate(phone, item)
                with closing(phone.dev.read(found.id, limit=MTP_IN_MEMORY + 1)) as blocks:
                    data = b"".join(blocks)
            use(io.BytesIO(data), len(data))
            return
        self._check_space(size)
        target = self.cache.temp_file(os.path.splitext(item.entry["name"])[1])
        try:
            with self._device(source, wait, item.path) as phone:
                found = self._locate(phone, item)
                with open(target, "xb") as out, closing(phone.dev.read(found.id)) as blocks:
                    for block in blocks:
                        out.write(block)
            use(str(target), target.stat().st_size)
        finally:
            self.cache.discard(target)

    @_on_request
    def full(self, source_id: str, path: str) -> tuple[str, str, str | bytes]:
        """(content key, media type, content) of an image for zooming in.

        The content is the path of the original if that is on a local source and browsers know
        the format. Anything else is made into a JPEG of at most FULL_SIZE pixels, which stays
        for a while (see FULL_KEPT), also without the source. Failures are not remembered.
        """
        item = self._item(source_id, path)
        if item.entry["kind"] != "image":
            raise WrongKindError("not_an_image")
        key = item.key("full")
        source = self._connected(source_id)
        original = self._local_file(source, item) if source is not None and source.type != "mtp" else None
        if original is not None and _extension(item) in BROWSER_IMAGES:
            return key, BROWSER_IMAGES[_extension(item)], original
        name = f"{FULL_PREFIX}{key}.jpg"
        with self._alone(key):
            data = self.cache.kept_data(name)
            if data is None:
                if source is None:
                    raise SourceDisconnectedError(source_id)
                data = self._render_full(source, item, original)
                self._keep_full(name, data, item.path)
        return key, "image/jpeg", data

    @contextmanager
    def _alone(self, key: str):
        """One request at a time makes a certain picture; the next one then finds it."""
        with self._made:
            self._made.wait_for(lambda: key not in self._making)
            self._making.add(key)
        try:
            yield
        finally:
            with self._made:
                self._making.discard(key)
                self._made.notify_all()

    def _render_full(self, source, item: Item, original: str | None) -> bytes:
        """``original``: path of a local image, None if it is on a phone."""
        size = item.entry["size"]
        through_file = original is None and size > MTP_IN_MEMORY
        self._check_space(FULL_BYTES + (size if through_file else 0))
        out = io.BytesIO()

        def render(picture) -> None:
            render_image(picture, FULL_SIZE, out, keep_profile=True, zoom=True)

        try:
            if original is None:
                self._mtp_picture(source, item, FULL_WAIT, render)
            else:
                render(original)
        except _Failed as exc:
            raise NoPreviewError(str(exc)) from None
        return out.getvalue()

    def _keep_full(self, name: str, data: bytes, title: str) -> None:
        temp = self.cache.temp_file(".jpg")
        try:
            with open(temp, "xb") as out:
                out.write(data)
            self.cache.keep(temp, name, title, FULL_FILE, FULL_KEPT)
        except FileNotFoundError:  # the cache was cleared just now: the picture is sent all the same
            log.info("%s not kept: the cache was cleared", name)
        finally:
            self.cache.discard(temp)

    @_on_request
    def frames(self, source_id: str, path: str) -> dict:
        """Stills of a video: cached, made now (local) or ``needs_transfer`` (MTP)."""
        item = self._item(source_id, path)
        if item.entry["kind"] != "video":
            raise WrongKindError("not_a_video")
        result = {"path": item.path, "available": False, "count": FRAME_COUNT, "needs_transfer": False,
                  "size": None, "estimated_seconds": None, "duration": None}
        if not self._frames_cached(item):
            kept = self._kept_video(item)  # of a phone, which need not be connected then
            source = self._connected(source_id) if kept is None else None
            if kept is None and source is None:
                raise NotCachedError("not_cached")
            if not self.tools.available:  # before offering a transfer that could not be used
                raise FfmpegMissingError("ffmpeg_missing")
            if kept is not None:
                video = str(kept)
            elif source.type == "mtp":
                _lrv, size, _suffix = self._transfer_target(source, item)
                result.update(needs_transfer=True, size=size, estimated_seconds=_estimate(size))
                return result
            else:
                with self._unless_gone(source):
                    video = self._stills_source(source, item)
            try:
                self._render_frames(item, video)
            except _Failed as exc:
                raise NoPreviewError(str(exc)) from None
        result["available"] = True
        result["duration"] = self.cache.durations([item.key("media")]).get(item.key("media"))
        return result

    def _frames_cached(self, item: Item) -> bool:
        return all(self.cache.has(item.key(f"frame-{i}")) for i in range(FRAME_COUNT))

    def _transfer_target(self, source, item: Item) -> tuple[bool, int, str]:
        """(is it the LRV?, size, suffix) of what a transfer would copy: the LRV if there is one.

        Which object that is, is looked up again in the session of the transfer.
        """
        entry = item.entry
        if entry["lrv"]:
            try:
                with self._device(source, DEVICE_WAIT, item.path) as phone:
                    self._locate(phone, item)
                    lrv = self._beside(phone, item, entry["lrv"])
                if lrv is not None and lrv.size:
                    return True, int(lrv.size), ".mp4"
            except (DeviceBusyError, IndexOutdatedError):
                raise
            except Exception:  # noqa: BLE001 - fall back to the video itself
                log.info("size of the LRV next to %s not readable", one_line(item.path), exc_info=True)
        return False, int(entry["size"]), os.path.splitext(entry["name"])[1] or ".mp4"

    @_on_request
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

    @_on_request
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

    def target_cover_keys(self, root: str) -> Callable[[str, os.stat_result], list[str]]:
        """``keys(path, st)``: where the cache may have a tile of a file below the local folder ``root``.

        Either from looking into its folder as a target, or from an indexed source it belongs to.
        """
        def inside(path: str, top: str) -> bool:
            path, top = os.path.normcase(path), os.path.normcase(top).rstrip(os.sep)
            return path == top or path.startswith(top + os.sep)

        sources = [(source_id, len(top.rstrip(os.sep)) + 1) for source_id, top in self.media.local_index_roots()
                   if inside(root, top)]

        def keys(path: str, st: os.stat_result) -> list[str]:
            folder, name = os.path.split(path)
            places = [(self._target_source(folder).id, name)]
            places += [(source_id, path[start:].replace(os.sep, "/")) for source_id, start in sources]
            return [cache_key(source_id, rel, st.st_size, st.st_mtime, "thumb") for source_id, rel in places]

        return keys

    def annotate_target(self, folder: str, files: list[dict]) -> None:
        """:meth:`annotate` for the files of a target folder."""
        self.annotate(self._target_source(folder).id, files, "")

    # -- playing videos
    def _video(self, source_id: str, path: str) -> Item:
        item = self._item(source_id, path)
        if not _is_playable(item):
            raise WrongKindError("not_a_video")
        return item

    @staticmethod
    def _kept_name(item: Item) -> str:
        return f"{PLAY_PREFIX}{item.key('play')}{_extension(item)}"

    def _kept_video(self, item: Item, watched: bool = False) -> Path | None:
        """The whole video as it was transferred from a phone, None if that is not there (any more)."""
        if not _is_playable(item):
            return None
        return self.cache.kept(self._kept_name(item), item.entry["size"], watched)

    def _local_file(self, source, item: Item) -> str:
        """Absolute path of an indexed file of a local source, as it was when indexed."""
        path = self._local_path(source, item)
        system.check_path(path)
        try:
            self._check_unchanged(path, item.entry)
        except IndexOutdatedError:
            if not os.path.isdir(source.path):  # drive or folder unplugged
                raise SourceDisconnectedError(source.id) from None
            raise
        return path

    def play_info(self, source_id: str, path: str) -> dict:
        """Can the video be played right now? Changes nothing and does not open the phone."""
        item = self._video(source_id, path)
        result = {"path": item.path, "ready": True, "needs_transfer": False, "size": item.entry["size"],
                  "estimated_seconds": None}
        if self._kept_video(item) is None:
            source = self._connected(source_id)
            if source is None:
                raise SourceDisconnectedError(source_id)
            if source.type == "mtp":
                result.update(ready=False, needs_transfer=True, estimated_seconds=_estimate(item.entry["size"]))
            else:
                self._local_file(source, item)
        return result

    def video_file(self, source_id: str, path: str) -> str:
        """The file to play: a local video itself, the transferred copy of one on a phone."""
        item = self._video(source_id, path)
        kept = self._kept_video(item, watched=True)
        if kept is not None:
            return str(kept)
        source = self._connected(source_id)
        if (source.type if source is not None else self.media.indexed_type(source_id)) == "mtp":
            raise NotTransferredError("not_transferred")
        if source is None:
            raise SourceDisconnectedError(source_id)
        return self._local_file(source, item)

    def open_video(self, source_id: str, path: str) -> None:
        """Play a video in the default program of Windows, see :func:`system.open_video`."""
        file = self.video_file(source_id, path)
        try:
            system.open_video(file)
        except FileNotFoundError:
            raise OpenError("not_found") from None
        except NotImplementedError:
            raise OpenError("unsupported") from None
        except OSError as exc:  # e.g. no program for this type (WinError 1155)
            log.warning("%s could not be opened", one_line(path), exc_info=True)
            raise OpenError("open_failed") from exc

    # -- MTP job: stills and playing
    def _phone(self, source_id: str):
        source = self._source(source_id)
        if source is None or not source.connected:
            raise SourceDisconnectedError(source_id)
        if source.type != "mtp":
            raise WrongKindError("not_a_phone")
        return source

    def start_frames_job(self, source_id: str, path: str) -> FramesJob:
        item = self._item(source_id, path)
        if item.entry["kind"] != "video":
            raise WrongKindError("not_a_video")
        kept = self._kept_video(item) is not None  # then nothing is transferred
        source = None if kept else self._phone(source_id)
        if not self.tools.available:
            raise FfmpegMissingError("ffmpeg_missing")
        self._check_no_job()
        if kept:
            lrv, size, suffix = False, item.entry["size"], _extension(item)
        else:
            lrv, size, suffix = self._transfer_target(source, item)  # may list a large folder: not under the lock
        with self._lock:
            return self._start_job(FramesJob(self, source, item, lrv, size, suffix))

    def start_play_job(self, source_id: str, path: str) -> FramesJob | None:
        """The transfer of a whole video for playing it: a new one or the one that is going on.

        None if the video was transferred already. Does not wait for the phone.
        """
        item = self._video(source_id, path)
        if self._kept_video(item) is not None:
            return None
        source = self._phone(source_id)
        with self._lock:
            job = self.job
            if (job is not None and not job.finished and not job.cancelling and job.play
                    and job.item.key("play") == item.key("play")):
                return job
            self._check_no_job()
            if self._kept_video(item) is not None:  # since the look above
                return None
            return self._start_job(FramesJob(self, source, item, False, item.entry["size"], _extension(item),
                                             playing=True))

    def _start_job(self, job: FramesJob) -> FramesJob:
        """Under the lock, so that only the one job that is started takes up space."""
        self._check_no_job()
        if self._kept_video(job.item) is None:
            if job.play:
                self.cache.trim(PLAY_KEPT - 1)
            self._check_space(job.total)
        self.job = job
        threading.Thread(target=job.run, daemon=True, name="sizeseeker-frames").start()
        return job

    def _check_no_job(self) -> None:
        if self.job is not None and not self.job.finished:
            raise FramesJobBusyError("frames_job_running")

    def cancel_frames_job(self) -> bool:
        job = self.job
        if job is None or job.finished:
            return False
        job.cancel()
        return True

    # -- background runs
    def _queue(self, source_id: str) -> None:
        """With its tiles: stills that are being made make way."""
        self._tiled.discard(source_id)
        if source_id not in self.pending:
            self.pending.append(source_id)

    def _indexed(self, source_id: str) -> None:
        with self._lock:
            self._declined.discard(source_id)  # indexed again by the user: that includes the tiles
            self._retries.pop(source_id, None)
            self._phone_files.pop(source_id, None)  # older than the index
            if not self.auto:
                return
            self._queue(source_id)
            self._start_next()

    def start(self, source_id: str) -> PreviewRun | None:
        """A run the user asked for. None: it comes next, after the stills another run is just making."""
        with self._lock:
            if self._making_stills() and self.run.source.id != source_id:
                self._look_up(source_id)
                self._queue(source_id)
                self._epoch += 1
                run = None
            else:
                run = self._start(source_id)
            self._declined.discard(source_id)
            self._retries.pop(source_id, None)
        return run

    def _start(self, source_id: str) -> PreviewRun:
        with self._lock:
            if self._running():
                raise PreviewsBusyError("previews_running")
            run = PreviewRun(self, *self._look_up(source_id))
            self.run = run
            if source_id in self.pending:
                self.pending.remove(source_id)
            self._tiled.discard(source_id)
            self._resumed.add(source_id)
            self._absent.pop(source_id, None)
            self._epoch += 1
        threading.Thread(target=self._run, args=(run,), daemon=True, name="sizeseeker-previews").start()
        return run

    def _look_up(self, source_id: str) -> tuple:
        """(source, its media files); raises if it is unknown, not indexed or not connected."""
        self._sources = (-1e9, {})  # fresh list: the source was just indexed / chosen
        source = self._source(source_id)
        entries = self.media.media_files(source_id)
        if source is None or not source.connected:
            raise SourceDisconnectedError(source_id)
        return source, entries

    def _run(self, run: PreviewRun) -> None:
        run.run()
        self._start_next()

    def _ended(self, run: PreviewRun, outcome: str) -> None:
        """Called by a run at its end, which sets its state: when may the source have another one?

        One that was interrupted gets it after the sources with tiles to make. Each of them
        is only once in the way (see ``_tiled``), so that all runs come to an end.
        """
        source_id = run.source.id
        with self._lock:
            if outcome == "interrupted" and run.cancelling:  # at the last moment
                outcome = "cancelled"
            if outcome == "interrupted" and source_id not in self.pending:  # it may be, indexed again
                self.pending.append(source_id)
                self._tiled.add(source_id)
            so_far, _due = self._retries.get(source_id, (0, None))
            if run.error_message == SOURCE_GONE and (run.made or run.stills_made):
                self._unplugged(source_id)
            elif source_id in self._declined:  # cancelled at the last moment
                self._retries.pop(source_id, None)
            elif run.error_message == DEVICE_FAILED or (run.error_message == SOURCE_GONE and so_far):
                due = self.clock() + RETRY_AFTER[so_far] if so_far < len(RETRY_AFTER) else None
                self._retries[source_id] = (so_far + 1, due)
            else:
                self._retries.pop(source_id, None)
            run.state = outcome

    def _running(self) -> bool:
        return self.run is not None and not self.run.finished

    def _making_stills(self) -> bool:
        run = self.run
        return run is not None and not run.finished and run.stage == "stills"

    def _start_next(self) -> None:
        """The first waiting source that can be started, unless a run is going on. Those without
        all their tiles go first.

        A source leaves the queue when its run is there, all under the lock, so
        that neither :meth:`cancel` nor the status can miss it.
        """
        with self._lock:
            while self.pending and not self._running():
                source_id = next((i for i in self.pending if i not in self._tiled), self.pending[0])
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
                    self._tiled.discard(source_id)

    def cancel(self) -> bool:
        """End the run, the queue and planned retries; none of these sources starts by itself
        again (see ``_declined``)."""
        with self._lock:
            self._epoch += 1
            stopped = self.pending + [i for i, (_count, due) in self._retries.items() if due is not None]
            self.pending.clear()
            self._tiled.clear()
            self._retries.clear()
            if self._running():
                self.run.cancel()
                stopped.append(self.run.source.id)
            self._declined.update(stopped)
        return bool(stopped)

    # -- going on by itself
    def watch(self, interval: float = WATCH_INTERVAL) -> None:
        """From now on make missing previews: at once, and whenever an indexed source is plugged in.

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
        """One look of the watcher: queues connected, indexed sources without all their tiles or
        stills. While stills are being made it looks as well, so that other tiles do not wait.

        Every source gets one such run per start of the app and per plugging in,
        not more: files that fail only for now would start it over and over. Only a
        run that ended because the phone delivered nothing is tried again a few times
        (RETRY_AFTER).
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
            now = self.clock()
            again = {i for i, (_count, due) in self._retries.items() if due is not None and due <= now}
            at_work = {*self.pending, self.run.source.id} if self._running() else set()
            new = [s for s in ready.values()
                   if s.id in indexed - at_work and (s.id in again or s.id not in self._resumed)]
        if not new:
            return []
        cached, failed = self.cache.keys(), self.cache.failures()
        missing = {s.id: self._missing(s, cached, failed) for s in new}
        with self._lock:
            if epoch != self._epoch or self._occupied():
                return []  # something happened meanwhile: the next look decides
            self._resumed.update(missing)
            for source_id in again & missing.keys() & self._retries.keys():
                self._retries[source_id] = (self._retries[source_id][0], None)
            found = [source_id for source_id, counts in missing.items() if any(counts)]
            for source_id in found:
                tiles, stills = missing[source_id]
                log.info("%d previews of %s (%s) are missing: going on", tiles + stills,
                         one_line(ready[source_id].name), source_id)
                self._queue(source_id)
                if not tiles:
                    self._tiled.add(source_id)
            self._start_next()
        return found

    def _occupied(self) -> bool:
        """Something is going on that should not be disturbed. Stills in the background are no such thing."""
        return ((self._running() and not self._making_stills()) or self._tiles_wait()
                or self.media.indexing is not None or (self.job is not None and not self.job.finished))

    def _unplugged(self, source_id: str) -> None:
        """The next time the source is seen counts as plugged in."""
        with self._lock:
            self._resumed.discard(source_id)
            self._absent.pop(source_id, None)
            self._retries.pop(source_id, None)

    def _note_absent(self, ready: dict) -> None:
        for source_id in list(self._resumed):
            if source_id in ready:
                self._absent.pop(source_id, None)
                continue
            self._absent[source_id] = self._absent.get(source_id, 0) + 1
            if self._absent[source_id] >= UNPLUGGED_AFTER:
                self._unplugged(source_id)

    def _missing(self, source, cached: set[str], failed: set[str]) -> tuple[int, int]:
        """How many (tiles of files, stills of videos) are neither cached nor known to fail, and can be made."""
        tiles, stills = self._without(*self._wanted(source.id, source.type), cached, failed)
        return len(tiles), len(stills)

    @staticmethod
    def _without(tiles: set[str], stills: dict[str, set[str]], cached: set[str], failed: set[str]) -> tuple:
        return tiles - cached - failed, {video: left for video, frames in stills.items()
                                         if video not in failed and (left := frames - cached)}

    def _wanted(self, source_id: str, source_type: str | None) -> tuple[set[str], dict[str, set[str]]]:
        """The keys of all tiles that can be made, and "frames" key -> keys of the stills of all videos
        a run makes them for, from the index alone."""
        try:
            entries = self.media.media_files(source_id)
        except (sqlite3.Error, UnknownSourceError, NotIndexedError):
            log.warning("unreadable media index of %s", source_id)
            return set(), {}
        no_ffmpeg = source_type != "mtp" and not self.tools.available
        tiles = {Item(source_id, e).key("thumb") for e in entries
                 if not (no_ffmpeg and e["kind"] == "video" and not e["thm"])}
        stills = {}
        if self._makes_stills(source_type):
            for video in (Item(source_id, e) for e in entries if e["kind"] == "video"):
                stills[video.key("frames")] = {video.key(f"frame-{i}") for i in range(FRAME_COUNT)}
        return tiles, stills

    def missing(self, source_id: str) -> int | None:
        """The sum of :meth:`open_previews`."""
        counts = self.open_previews(source_id)
        return None if counts is None else sum(counts)

    def _can_start(self, source_id: str) -> bool:
        pending, run = list(self.pending), self.run  # in this order, see _start
        if run is not None and not run.finished:
            if run.stage != "stills" or run.source.id == source_id:
                return False
        elif pending:
            return False
        return source_id not in pending and self.media.indexing != source_id

    def open_previews(self, source_id: str) -> tuple[int, int] | None:
        """How many (tiles, videos with all their stills) the user could have made by :meth:`start`.

        None while that is not possible: the source is being made or waits for it, a run makes the
        tiles of another one, or the source is being indexed or has no index.

        Asked for all the time by the open page: the whole index is only read when it is new, the
        cache was cleared or ffmpeg was found, the cache only when something was added to it. Never looks for
        the source itself, so whether it is connected is for the caller to know.
        """
        if not self._can_start(source_id):
            return None
        with self._open_lock:
            index = self.media.index_stamp(source_id)
            if index is None:
                self._open.pop(source_id, None)
                return None
            clears, changes = self.cache.clears, self.cache.changes  # before looking
            ffmpeg = self.tools.available  # what can be made, if it is found later (see tools)
            known = self._open.get(source_id)
            if known is not None and known[0] == (index, clears, ffmpeg):
                _, seen, tiles, stills = known
            else:
                seen, source_type = None, self.media.indexed_type(source_id)
                tiles, stills = self._wanted(source_id, source_type) if source_type else (set(), {})
            if (tiles or stills) and seen != changes:
                tiles, stills = self._without(tiles, stills, self.cache.keys(), self.cache.failures())
            self._open[source_id] = ((index, clears, ffmpeg), changes, tiles, stills)
            return len(tiles), len(stills)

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
            self._retries.clear()
            self.cache.clear()

    def status(self, source_id: str | None = None) -> dict:
        """``source_id``: also what this source is ``missing``, see :meth:`open_previews`."""
        tools = self.tools
        counts = self.open_previews(source_id) if source_id else None
        run, job = self.run, self.job
        return {
            "missing": None if counts is None else {"source": source_id, "count": sum(counts),
                                                    "tiles": counts[0], "stills": counts[1]},
            "run": run.status() if run else None,
            "pending": list(self.pending),
            "job": job.status() if job else None,
            "ffmpeg": tools.available,
            "ffmpeg_version": tools.version,
            "ffmpeg_license": tools.license,
            "ffmpeg_origin": tools.origin,
            "cache": self.cache.size(),
        }
