"""Operating-system helpers: drives, file types, revealing paths in Explorer, opening videos."""

from __future__ import annotations

import os
import re
import shutil
import string
import subprocess
import sys
from pathlib import Path

from .media_names import MEDIA_VIDEO_EXTENSIONS

IMAGE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".svg", ".webp", ".heic", ".ico",
}


_DRIVE_PATH = re.compile(r"[A-Za-z]:[\\/]")


class PathError(ValueError):
    """The spelling of a path was refused; ``code`` is for the API."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def check_path(path: str) -> None:
    """Refuse (PathError) every path that does not start at a drive letter. Never touches the disk.

    To be called before anything else looks at a path from outside: only asking
    whether ``\\\\server\\share`` exists contacts that server, and Windows may send
    the user's credentials along. A list of what is allowed covers all spellings
    of network and device paths (``//server``, ``\\\\?\\UNC\\...``, ``\\??\\UNC\\...``).
    Network drives the user connected to a letter pass.
    """
    if _DRIVE_PATH.match(path) if os.name == "nt" else path.startswith("/"):
        return
    if path.startswith(("\\", "/")):
        raise PathError("not_local", "Only paths on a drive letter, no network or device paths")
    raise PathError("invalid_path", "Path must be absolute")


def one_line(text) -> str:
    """``text`` (e.g. a file name) for a log line: line breaks and control characters escaped."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in str(text))


def data_dir() -> Path:
    """Per-user folder for logs and the search index (override: SIZESEEKERWEB_DATA)."""
    override = os.environ.get("SIZESEEKERWEB_DATA")
    if override:
        path = Path(override)
    else:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
        path = Path(base) / "SizeSeekerWeb"
    path.mkdir(parents=True, exist_ok=True)
    return path


def user_folders() -> set[str]:
    """The folder of the user (``C:\\Users\\name``), as Windows knows it and as the environment says."""
    folders = {os.path.expanduser("~")}
    if sys.platform == "win32":
        import ctypes
        import uuid

        profile = uuid.UUID("{5E6C858F-0E22-4760-9AFE-EA3317B67173}").bytes_le  # FOLDERID_Profile
        found = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(profile, 0, None, ctypes.byref(found)) == 0 and found.value:
            folders.add(found.value)
        ctypes.windll.ole32.CoTaskMemFree(found)
    return {folder for folder in folders if os.path.isabs(folder)}


def list_drive_roots() -> list[str]:
    if hasattr(os, "listdrives"):  # Windows, Python 3.12+
        try:
            return sorted(os.listdrives())
        except OSError:
            pass
    if os.name == "nt":
        return [f"{c}:\\" for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")]
    return ["/"]


def volume_label(root: str) -> str:
    if os.name != "nt":
        return ""
    import ctypes

    buf = ctypes.create_unicode_buffer(261)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(root), buf, len(buf), None, None, None, None, 0
    )
    return buf.value if ok else ""


def list_drives() -> list[dict]:
    drives = []
    for root in list_drive_roots():
        try:
            usage = shutil.disk_usage(root)
        except OSError:  # e.g. empty card reader or DVD drive
            continue
        drives.append(
            {
                "path": root,
                "label": volume_label(root),
                "total": usage.total,
                "used": usage.used,
                "free": usage.free,
            }
        )
    return drives


def file_kind(name: str) -> str:
    return "image" if os.path.splitext(name)[1].lower() in IMAGE_EXTENSIONS else "file"


def reveal_in_explorer(path: str) -> None:
    """Show ``path`` in Windows Explorer. Files are selected, never opened/executed."""
    check_path(path)
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    path = os.path.normpath(path)
    if sys.platform != "win32":
        raise NotImplementedError("Explorer is only available on Windows")
    from . import foreground

    # '"' is not allowed in Windows paths, so quoting cannot be broken out of.
    if os.path.isdir(path):
        command, folder = f'explorer "{path}"', path
    else:
        command, folder = f'explorer /select,"{path}"', os.path.dirname(path)
    before = foreground.explorer_windows()
    subprocess.Popen(command)  # noqa: S603 - fixed program, validated path
    foreground.focus_explorer_async(before, folder)


def open_video(path: str) -> None:
    """Open a video like a double click does: starts the program the user has set for this type of video.

    The only place where the app has Windows open a file. What that does depends on the
    type alone, so nothing but the extensions of videos gets there: no programs, scripts,
    shortcuts or folders. The caller decides which videos may be opened.
    """
    check_path(path)
    path = os.path.normpath(path)
    if ":" in path[2:]:  # an NTFS stream: the type of "x.exe:y.mp4" is not the one of the file
        raise PathError("invalid_path", "No colon allowed after the drive letter")
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    if sys.platform != "win32":
        raise NotImplementedError("Opening videos is only available on Windows")
    if os.path.splitext(path)[1].lower() not in MEDIA_VIDEO_EXTENSIONS:
        raise PathError("wrong_kind", "Only videos can be opened")
    os.startfile(path)  # without a verb: what a double click does
