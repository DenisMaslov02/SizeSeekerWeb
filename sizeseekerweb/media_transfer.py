"""Copies the files of the plan into their target folders, checks every copy and, as the last
step of moving and only when the user asks for it, deletes the originals.

The only module that writes, renames or removes anything on the user's drives:

* a copy is written to ``.ssw-<run id>-<nr>.part`` in its target folder, which has to
  exist, and then renamed. Nothing that exists is ever replaced: if the name is taken by
  another content, the copy becomes ``Name (1).ext``, ``Name (2).ext`` ...;
* removed are only these part files and an own copy that turned out to be wrong;
* originals are only read by a run. :class:`Deletion` puts those on drives of the PC into the
  recycle bin, and has those on a phone, where there is none, deleted by
  :meth:`wpd.DeletingDevice.delete_object`;
* for the target folders the user wants, :meth:`TransferManager.create_folder` makes one new folder in an
  existing one, and :meth:`TransferManager.rename_folder` gives one another name in the same place. Never on
  a phone, and no folder is ever deleted or replaced.

The folder in which Windows shows the files of phones (:func:`media_plan.on_phone`) is a phone in all of this:
never a target, and what is copied from there is not deleted.

Every file ends with a status and, if something was in the way,
a reason (both are codes for the UI):

``copied``         written, then read back from the disk itself: H2 = H1
``already_saved``  the target folder had a file with this name (or ``Name (n)``) and content
``skipped``        not tried, ``failed`` tried without success, ``not_processed`` the run ended first

H1 is the SHA-256 of the original while it is copied, H2 the one of the copy. Files that are
to be moved from a phone are read there a second time (H3). Only a run in the mode "move"
finds out which originals could be deleted (``deletable``), and any doubt means no. A run
lives in memory: after a restart of the app only its log is left, and nothing can be deleted.

Deleting needs a run that is done, the confirmation typed by the user and the numbers of the
files. Right before each of them, its copy has to be exactly the checked one and is kept open, so
that nobody can change or remove it meanwhile; the original is looked up again and has to be
exactly the one that was read. So of files that are each other's copy one always stays. What
happened to an original is told by ``original``:

``recycled``             in the recycle bin, where it was seen afterwards
``deleted``              on a phone: deleted, and not listed there any more
``kept``                 nothing happened to it, see the reason
``still_there``          the phone was asked to delete it, but still lists it
``unconfirmed``          nobody knows
``deleted_permanently``  gone without being in the recycle bin, which must not happen: everything stops

The log, ``<data dir>/media/runs/<run id>.jsonl``, is only ever appended to. Every line is on
the disk before the run goes on, and without the log it does not go on.
"""

from __future__ import annotations

import errno
import functools
import hashlib
import itertools
import json
import logging
import mmap
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import threading
import time
import unicodedata
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import __version__, wpd
from .media_index import MediaIndexManager, NotIndexedError, UnknownSourceError
from .media_plan import (
    PlanError,
    PlanStore,
    check_local_drive,
    check_pc_folder,
    check_target_format,
    on_phone,
    path_below,
)
from .media_preview import PhoneSession
from .media_sources import NotOnPhoneError, PhoneFiles, is_system_dir, volume_serial
from .system import PathError, check_path, one_line

log = logging.getLogger(__name__)

CHUNK = 4 * 1024 * 1024        # multiple of every sector size, see read_unbuffered
LOCK_PAUSES = (0.05, 0.1, 0.25, 0.6)  # seconds between five tries with a new file a virus scanner looks at
OPEN_PAUSE = 1.0               # seconds until opening a phone is tried a second time
DEVICE_ERRORS = 10             # files in a row a connected phone fails to deliver: the rest is not tried
MAX_NAME = 255                 # longest file name of all usual file systems
FAT_LIMIT = 2**32 - 1          # largest file on FAT32, which then says "disk full"
MODES = ("copy", "move")
RUN_ID = re.compile(r"[0-9a-f]{32}")
LOG_SUFFIX = ".jsonl"

STATUSES = ("waiting", "running", "copied", "already_saved", "skipped", "failed", "not_processed")
SAVED = ("copied", "already_saved")

CONFIRMATION = "L\u00d6SCHEN"  # what the user has to type, character by character
DELETE_ERRORS = 3              # originals in a row a phone fails to delete: the rest is not tried
TURN = 0.005                   # seconds between two originals on a phone in which others can use it
BIN_RESERVE = 64 * 1024 * 1024  # of a recycle bin stay free, or 1 %: how Windows rounds is not known
MAX_PATH = 260                 # Windows does not recycle files with longer paths, it destroys them
UNFINISHED = ("waiting", "deleting", "checking")
ORIGINALS = (*UNFINISHED, "recycled", "deleted", "kept", "still_there", "unconfirmed", "deleted_permanently")


class TransferError(RuntimeError):
    """A run cannot be started, a folder not be created or renamed; ``code`` is for the API, ``info`` goes
    into the answer as well."""

    def __init__(self, code: str, message: str, status: int = 409, **info) -> None:
        super().__init__(message)
        self.code, self.message, self.status, self.info = code, message, status, info


class LogError(Exception):
    """The log cannot be written: nothing may be copied any more."""


class Problem(Exception):
    """Why a file is not copied. ``detail``: the technical side of it, if there is one."""

    def __init__(self, reason: str, detail="", status: str = "failed") -> None:
        super().__init__(reason)
        self.reason, self.status = reason, status
        self.detail = one_line(detail) or (type(detail).__name__ if isinstance(detail, Exception) else "")


def _refused(exc: PathError | PlanError, status: str = "failed") -> Problem:
    """A path that must not be used."""
    return Problem("on_phone" if exc.code == "on_phone" else "not_local", exc, status)


class SourceGone(Exception):
    """The source is not connected any more."""


class _Cancelled(Exception):
    """The user does not want to wait for the end of the file."""


# ---------------------------------------------------------------- names
_FORBIDDEN = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_RESERVED = re.compile(r"(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(COM|LPT)[0-9¹²³]) *(\..*)?",
                       re.IGNORECASE | re.DOTALL)


def valid_name(name: str) -> bool:
    """May a file be called that on Windows? ``a:b.jpg`` would be a stream hidden in the file
    ``a``, ``CON.jpg`` a device, and a dot or space at the end would silently be dropped."""
    return bool(name) and not (_FORBIDDEN.search(name) or name.endswith((".", " ")) or _RESERVED.fullmatch(name))


def numbered(name: str, number: int) -> str:
    """``photo.jpg`` -> ``photo (1).jpg``; only the last dot separates the extension."""
    if not number:
        return name
    stem, extension = os.path.splitext(name)
    return f"{stem} ({number}){extension}"


# ---------------------------------------------------------------- access to files
if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    GENERIC_READ = 0x80000000
    FILE_APPEND_DATA = 0x4
    FILE_SHARE_READ = 0x1
    CREATE_NEW, OPEN_EXISTING = 1, 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    FILE_FLAG_NO_BUFFERING = 0x20000000
    FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                      wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                   ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    def _open_handle(path: str, access: int, disposition: int, flags: int) -> int:
        """Shared with other readers only."""
        handle = _kernel32.CreateFileW(path, access, FILE_SHARE_READ, None, disposition, flags, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def read_unbuffered(path: str):
        """Blocks of a file straight from the disk, past the file cache of Windows, which would
        only show what was meant to be written.

        Position, length and buffer must be multiples of the sector size: the buffer is from
        mmap (starts at a memory page) and every read asks for a whole CHUNK. Only the last one
        returns less. A block is valid until the next one is asked for.
        """
        handle = _patiently(lambda: _open_handle(path, GENERIC_READ, OPEN_EXISTING,
                                                 FILE_FLAG_NO_BUFFERING | FILE_FLAG_SEQUENTIAL_SCAN))
        try:
            buffer = mmap.mmap(-1, CHUNK)
            address = ctypes.addressof(ctypes.c_char.from_buffer(buffer))
            view = memoryview(buffer)
            got = wintypes.DWORD(CHUNK)
            while got.value == CHUNK:
                if not _kernel32.ReadFile(handle, address, CHUNK, ctypes.byref(got), None):
                    raise ctypes.WinError(ctypes.get_last_error())
                if got.value:
                    yield view[:got.value]
        finally:
            _kernel32.CloseHandle(handle)

    def _open_log(path: str, new: bool) -> int:
        """A file descriptor that can only append, and the only one that can write at all: as long
        as it is open, no other instance of the app takes the run for one that broke off."""
        handle = _open_handle(path, GENERIC_READ | FILE_APPEND_DATA, CREATE_NEW if new else OPEN_EXISTING,
                              FILE_ATTRIBUTE_NORMAL)
        return msvcrt.open_osfhandle(handle, os.O_APPEND)

    def _rename_new(old: str, new: str) -> None:
        os.rename(old, new)  # own part file -> its final name next to it; never replaces on Windows

    def _hold(path: str) -> int:
        """A file descriptor that keeps everybody from changing, renaming or deleting the file."""
        return msvcrt.open_osfhandle(_open_handle(path, GENERIC_READ, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL), 0)
else:
    def read_unbuffered(path: str):
        with open(path, "rb", buffering=0) as file:
            while block := file.read(CHUNK):
                yield block

    def _open_log(path: str, new: bool) -> int:
        import fcntl

        fd = os.open(path, os.O_RDWR | os.O_APPEND | (os.O_CREAT | os.O_EXCL if new else 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise
        return fd

    def _rename_new(old: str, new: str) -> None:
        os.link(old, new)  # a rename would replace ``new`` here
        os.unlink(old)     # own part file

    def _hold(path: str) -> int:
        return os.open(path, os.O_RDONLY)


def _patiently(action):
    """``action()``, tried again while another program has the (just written) file open."""
    for pause in LOCK_PAUSES:
        try:
            return action()
        except PermissionError:
            time.sleep(pause)
    return action()


def _state(st: os.stat_result) -> tuple:
    """Changes when a path leads to another file or the file was written to."""
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _remove_own(path: str, state: tuple | None = None) -> bool:
    """Removes a file this module made; False if it is (or may be) still there.

    ``state``: only if it is still exactly that file, at every try.
    """
    def remove() -> bool:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or (state is not None and _state(st) != state):
            return False
        os.remove(path)  # own part file or own wrong copy in a target folder
        return True

    try:
        return _patiently(remove)
    except FileNotFoundError:
        return os.path.isdir(os.path.dirname(path))  # else its drive is gone, and the file with it
    except OSError:
        log.warning("could not remove %s", one_line(path), exc_info=True)
        return False


def _target_problem(exc: OSError, path: str, size: int = 0, other: str = "write_error") -> Problem:
    """What an error of the file ``path`` in a target folder means."""
    folder, name = os.path.split(path)
    code = getattr(exc, "winerror", None)
    if not os.path.isdir(folder):
        reason = "target_missing"
    elif exc.errno == errno.ENOSPC or code in (39, 112):  # ERROR_HANDLE_DISK_FULL, ERROR_DISK_FULL
        reason = "file_too_large" if size > FAT_LIMIT and _free(folder) > size else "insufficient_space"
    elif exc.errno == errno.EFBIG or code == 223:  # ERROR_FILE_TOO_LARGE
        reason = "file_too_large"
    elif len(name) > MAX_NAME or exc.errno == errno.ENAMETOOLONG or code == 206 or (
            len(path) >= 260 and isinstance(exc, FileNotFoundError)):  # long paths are switched off
        reason = "path_too_long"
    elif other == "write_error" and (isinstance(exc, PermissionError) or exc.errno == errno.EROFS or code == 19):
        reason = "target_not_writable"
    else:
        reason = other
    return Problem(reason, exc)


def _free(folder: str) -> int:
    try:
        return shutil.disk_usage(folder).free
    except OSError:
        return 0


# ---------------------------------------------------------------- recycle bin
# Windows destroys a file without a word when it cannot recycle it, and reports the same success. So it is
# checked before every file whether it would (it fills up meanwhile), the guard stops Windows if it is about
# to do something else, and the file has to be in the bin afterwards. See spikes/transfer_probe.py.
@dataclass
class BinState:
    """What is known about the recycle bin of a volume. None: unknown, so nothing is deleted."""
    volume: str | None = None      # {GUID}
    drive_type: int | None = None  # 3: fixed
    policy: str | None = None      # a group policy that concerns the bin
    nuke: int | None = None        # NukeOnDelete: 0 if there is a bin
    capacity: int | None = None
    used: int | None = None

    def problem(self, path: str, size: int) -> Problem | None:
        """Why a file must not be deleted, None if it can be tried."""
        if self.drive_type != 3:
            return Problem("no_recycle_bin", f"type of the drive: {self.drive_type}")
        if self.policy:
            return Problem("no_recycle_bin", f"group policy {self.policy}")
        if self.volume is None or self.nuke is None or not self.capacity or self.used is None:
            return Problem("no_recycle_bin", "its settings are not known")
        if self.nuke != 0:
            return Problem("no_recycle_bin", "switched off for this drive")
        length = len(path.encode("utf-16-le", "surrogatepass")) // 2
        if length >= MAX_PATH:
            return Problem("path_too_long", f"{length} characters")
        if self.used + size > self.capacity - max(BIN_RESERVE, self.capacity // 100):
            return Problem("recycle_bin_full", f"{self.used} of {self.capacity} bytes used, {size} more")
        return None


@dataclass
class Recycling:
    """What Windows did when it was asked to recycle a file."""
    item: str | None = None     # path in the recycle bin
    error: str | None = None
    refused: str | None = None  # why the guard stopped it: "not_recycled" | "wrong_file"


if sys.platform == "win32":
    import winreg

    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400
    FOF_NO_CONNECTED_ELEMENTS = 0x2000  # x.htm does not take the folder x_files along
    FOFX_RECYCLEONDELETE = 0x00080000
    FOFX_EARLYFAILURE = 0x00100000
    NO_UI = FOF_SILENT | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_NO_CONNECTED_ELEMENTS | FOFX_EARLYFAILURE
    RECYCLE = NO_UI | FOF_ALLOWUNDO | FOFX_RECYCLEONDELETE
    TSF_DELETE_RECYCLE_IF_POSSIBLE = 0x80
    SIGDN_FILESYSPATH = 0x80058000
    S_OK = 0
    E_ABORT = -2147467260  # 0x80004004
    EXPLORER = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume"
    POLICIES = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"

    class _SHQUERYRBINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("i64Size", ctypes.c_longlong), ("i64NumItems", ctypes.c_longlong)]

    def _registry(root: int, key: str, name: str):
        try:
            with winreg.OpenKey(root, key) as opened:
                return winreg.QueryValueEx(opened, name)[0]
        except FileNotFoundError:
            return None

    def _bin_folder(path: str) -> tuple[str, str | None]:
        """(drive or mount point, {GUID} of its volume). None for e.g. ``subst`` and network drives."""
        mount, name = ctypes.create_unicode_buffer(32768), ctypes.create_unicode_buffer(64)
        if not _kernel32.GetVolumePathNameW(ctypes.c_wchar_p(path), mount, len(mount)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not _kernel32.GetVolumeNameForVolumeMountPointW(mount, name, len(name)):
            return mount.value, None
        return mount.value, re.search(r"\{.*\}", name.value)[0]

    def _bin_state(path: str) -> BinState:
        """Only reads. Whatever cannot be read stays unknown."""
        state = BinState()
        try:
            mount, volume = _bin_folder(path)
            if volume is None or _bin_folder(os.path.realpath(path))[1] != volume:
                return state
            state.drive_type = _kernel32.GetDriveTypeW(ctypes.c_wchar_p(mount))
            for root, hive in ((winreg.HKEY_CURRENT_USER, "HKCU"), (winreg.HKEY_LOCAL_MACHINE, "HKLM")):
                if _registry(root, POLICIES, "NoRecycleFiles"):
                    state.policy = f"NoRecycleFiles ({hive})"
                elif _registry(root, POLICIES, "RecycleBinSize") is not None:
                    state.policy = f"RecycleBinSize ({hive})"
            nuke = _registry(winreg.HKEY_CURRENT_USER, rf"{EXPLORER}\{volume}", "NukeOnDelete")
            megabytes = _registry(winreg.HKEY_CURRENT_USER, rf"{EXPLORER}\{volume}", "MaxCapacity")
            info = _SHQUERYRBINFO(ctypes.sizeof(_SHQUERYRBINFO))
            ctypes.OleDLL("shell32").SHQueryRecycleBinW(ctypes.c_wchar_p(mount), ctypes.byref(info))
            if isinstance(nuke, int) and isinstance(megabytes, int):
                state.volume, state.nuke, state.capacity = volume, nuke, megabytes * 1024 * 1024
                state.used = info.i64Size
        except OSError:
            log.info("the recycle bin for %s is not known", one_line(path), exc_info=True)
            return BinState(drive_type=state.drive_type, policy=state.policy)
        return state

    @functools.cache
    def _shell():
        """(comtypes, class of the file operation, its interface, class of the guard, path -> shell item). There is no
        type library for them: number and order of the methods must match shobjidl_core.h."""
        import comtypes
        from comtypes import COMMETHOD, GUID, COMObject, IUnknown

        DWORD, HWND, TEXT, VOID, POINTER = (wintypes.DWORD, wintypes.HWND, ctypes.c_wchar_p, ctypes.c_void_p,
                                            ctypes.POINTER)

        def method(name: str, *types):
            return COMMETHOD([], ctypes.HRESULT, name, *[(["in"], t) for t in types])

        class IShellItem(IUnknown):
            _iid_ = GUID("{43826D1E-E718-42EE-BC55-A1E261C37BFE}")
            _methods_ = [
                method("BindToHandler", VOID, POINTER(GUID), POINTER(GUID), POINTER(VOID)),
                method("GetParent", POINTER(VOID)),
                method("GetDisplayName", DWORD, POINTER(VOID)),
                method("GetAttributes", DWORD, POINTER(DWORD)),
                method("Compare", VOID, DWORD, POINTER(ctypes.c_int)),
            ]

        ITEM, RESULT = POINTER(IShellItem), ctypes.c_long  # c_long: arrives as a plain number

        class ISink(IUnknown):
            """IFileOperationProgressSink"""
            _iid_ = GUID("{04B0F1A7-9490-44BC-96E1-4296A31252E2}")
            _methods_ = [
                method("StartOperations"),
                method("FinishOperations", RESULT),
                method("PreRenameItem", DWORD, ITEM, TEXT),
                method("PostRenameItem", DWORD, ITEM, TEXT, RESULT, ITEM),
                method("PreMoveItem", DWORD, ITEM, ITEM, TEXT),
                method("PostMoveItem", DWORD, ITEM, ITEM, TEXT, RESULT, ITEM),
                method("PreCopyItem", DWORD, ITEM, ITEM, TEXT),
                method("PostCopyItem", DWORD, ITEM, ITEM, TEXT, RESULT, ITEM),
                method("PreDeleteItem", DWORD, ITEM),
                method("PostDeleteItem", DWORD, ITEM, RESULT, ITEM),
                method("PreNewItem", DWORD, ITEM, TEXT),
                method("PostNewItem", DWORD, ITEM, TEXT, TEXT, DWORD, RESULT, ITEM),
                method("UpdateProgress", ctypes.c_uint, ctypes.c_uint),
                method("ResetTimer"),
                method("PauseTimer"),
                method("ResumeTimer"),
            ]

        SINK = POINTER(ISink)

        class IOperation(IUnknown):
            """IFileOperation; of its methods, only those up to the last one needed."""
            _iid_ = GUID("{947AAB5F-0A5C-4C13-B4D6-4BF7836FC9F8}")
            _methods_ = [
                method("Advise", SINK, POINTER(DWORD)),
                method("Unadvise", DWORD),
                method("SetOperationFlags", DWORD),
                method("SetProgressMessage", TEXT),
                method("SetProgressDialog", VOID),
                method("SetProperties", VOID),
                method("SetOwnerWindow", HWND),
                method("ApplyPropertiesToItem", ITEM),
                method("ApplyPropertiesToItems", VOID),
                method("RenameItem", ITEM, TEXT, SINK),
                method("RenameItems", VOID, TEXT),
                method("MoveItem", ITEM, ITEM, TEXT, SINK),
                method("MoveItems", VOID, ITEM),
                method("CopyItem", ITEM, ITEM, TEXT, SINK),
                method("CopyItems", VOID, ITEM),
                method("DeleteItem", ITEM, SINK),
                method("DeleteItems", VOID),
                method("NewItem", ITEM, DWORD, TEXT, TEXT, SINK),
                method("PerformOperations"),
            ]

        def shell_item(path: str):
            item = ITEM()
            ctypes.OleDLL("shell32").SHCreateItemFromParsingName(
                TEXT(path), None, ctypes.byref(IShellItem._iid_), ctypes.byref(item))
            return item

        def item_path(item) -> str | None:
            if not item:
                return None
            text = VOID()
            item.GetDisplayName(SIGDN_FILESYSPATH, ctypes.byref(text))
            try:
                return ctypes.wstring_at(text)
            finally:
                ctypes.windll.ole32.CoTaskMemFree(text)

        class RecycleGuard(COMObject):
            """Lets exactly one expected file pass, and only if Windows is going to recycle it.

            Every method needs ``this``: without it comtypes drops the returned number and answers S_OK,
            and Windows destroys the file. An exception becomes a failure, which stops Windows as well.
            All methods are there, because comtypes answers E_NOTIMPL for missing ones.
            """
            _com_interfaces_ = [ISink]

            def __init__(self, path: str, state: tuple) -> None:
                super().__init__()
                self.state, self.done = state, Recycling()
                self.paths = {os.path.normcase(path), os.path.normcase(os.path.realpath(path))}
                self.passed = False

            def PreDeleteItem(self, this, flags, item):
                if not flags & TSF_DELETE_RECYCLE_IF_POSSIBLE:
                    self.done.refused = "not_recycled"
                    return E_ABORT
                path = item_path(item)
                if self.passed or os.path.normcase(path) not in self.paths or _state(os.lstat(path)) != self.state:
                    self.done.refused = "wrong_file"
                    return E_ABORT
                self.passed = True
                return S_OK

            def PostDeleteItem(self, this, flags, item, result, created):
                self.done.item = item_path(created)  # none if the file was destroyed
                return S_OK

            def _pass(self, this, *args):
                return S_OK

            def _refuse(self, this, *args):
                return E_ABORT

            StartOperations = FinishOperations = UpdateProgress = ResetTimer = PauseTimer = ResumeTimer = _pass
            PostRenameItem = PostMoveItem = PostCopyItem = PostNewItem = _pass
            PreRenameItem = PreMoveItem = PreCopyItem = PreNewItem = _refuse

        return comtypes, GUID("{3AD05575-8857-4850-9277-11B85BDB8E09}"), IOperation, RecycleGuard, shell_item

    def _shell_recycle(path: str, state: tuple, flags: int = RECYCLE) -> Recycling:
        """Has Windows put one original into the recycle bin (IFileOperation). What it says is no proof.

        Runs in the calling thread, which has to be one of our own: COM is initialised in it (apartment
        threaded, like :mod:`wpd` does) and stays so, no COM object may outlive its apartment.
        """
        guard = None
        try:
            comtypes, operation_class, interface, RecycleGuard, shell_item = _shell()
            comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
            guard = RecycleGuard(path, state)  # referenced until the operation is over
            operation = comtypes.CoCreateInstance(operation_class, interface, comtypes.CLSCTX_INPROC_SERVER)
            operation.SetOperationFlags(flags)
            operation.DeleteItem(shell_item(path), guard)  # IFileOperation: original with checked copy -> recycle bin
            operation.PerformOperations()
            return guard.done
        except Exception as exc:  # noqa: BLE001 - COM errors; the caller looks what became of the file
            done = guard.done if guard is not None else Recycling()
            code = wpd.hresult(exc)
            done.error = f"0x{code:08X}" if code else one_line(repr(exc))
            return done
else:
    def _bin_state(path: str) -> BinState:
        return BinState()

    def _shell_recycle(path: str, state: tuple) -> Recycling:
        return Recycling(error="only on Windows")


# ---------------------------------------------------------------- log
class RunLog:
    """``<run id>.jsonl``: one JSON object per line, only appended to. Nobody else can write to it
    while it is open (OSError)."""

    def __init__(self, path: Path, new: bool) -> None:
        self.path = path
        if new:
            path.parent.mkdir(parents=True, exist_ok=True)  # <data dir>/media/runs only
        self._fd: int | None = _open_log(str(path), new)
        self._start = b"" if new or path.read_bytes().endswith(b"\n") else b"\n"  # the last line broke off

    def add(self, *events: dict) -> None:
        """Returns when the lines are on the disk. LogError if not; the log stays closed then."""
        now = datetime.now().astimezone().isoformat(timespec="milliseconds")
        # backslashreplace: lone surrogates of file names become JSON escapes
        data = self._start + b"".join(
            json.dumps({"time": now, **event}, ensure_ascii=False).encode("utf-8", "backslashreplace") + b"\n"
            for event in events)
        if self._fd is None:
            raise LogError("the log is closed")
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(self._fd, view):]
            os.fsync(self._fd)
            self._start = b""
        except OSError as exc:
            log.error("could not write %s", self.path, exc_info=True)
            self.close()
            raise LogError(str(exc)) from exc

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                log.warning("could not close %s", self.path, exc_info=True)


def read_log(path: Path) -> list[dict]:
    """The lines that can be read: the last one may have broken off."""
    events = []
    for line in path.read_bytes().split(b"\n"):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _log_closed(path: Path) -> bool:
    """The last line says that there is nothing left to clean up (saves reading long logs)."""
    with open(path, "rb") as file:
        file.seek(0, os.SEEK_END)
        file.seek(max(0, file.tell() - 4096))
        last = file.read().rstrip(b"\n").rpartition(b"\n")[2]
    try:
        event = json.loads(last)
    except ValueError:
        return False
    return (isinstance(event, dict) and event.get("event") in ("end", "delete_end", "closed")
            and not event.get("parts_left"))


# ---------------------------------------------------------------- one file
@dataclass
class TransferFile:
    """A file of the run. The object id a phone had for it when it was indexed is left out on
    purpose: it may belong to another file by now."""
    nr: int
    source: str                         # source id
    source_name: str
    source_type: str                    # "local" | "mtp"
    path: str                           # in the index, relative to the source
    name: str
    target: str                         # folder
    size: int
    modified: float | None = None       # of the original, as indexed
    reads: int = 2                      # how often the whole file is read: the progress counts all of them
    status: str = "waiting"
    reason: str | None = None
    detail: str = ""
    deletable: bool = False
    h1: str | None = None
    h2: str | None = None
    h3: str | None = None
    doubt: str | None = None            # why the original must stay although it is saved
    # the original when it was read last, the copy when it was checked
    source_path: str | None = None      # local originals only
    source_modified: float | None = None
    source_mtime_ns: int | None = None  # local originals only
    source_state: tuple | None = None   # local originals only, _state()
    copy: str | None = None
    copy_state: tuple | None = None     # _state(): device, file id, size, date
    leftover: str | None = None         # an own file that could not be removed
    finished_at: float | None = None
    revision: int = 0
    # what became of the original
    original: str | None = None         # one of ORIGINALS, None: nobody asked to delete it
    original_reason: str | None = None
    original_detail: str = ""
    recycled: str | None = None         # its path in the recycle bin
    tried: bool = False                 # deleting it began once; there is no second try

    @property
    def weight(self) -> int:
        return self.size * self.reads

    def describe(self) -> dict:
        """For the log and, with :meth:`describe_original`, the API."""
        return {"nr": self.nr, "status": self.status, "reason": self.reason, "detail": self.detail,
                "source": self.source, "source_name": self.source_name, "source_type": self.source_type,
                "path": self.path, "name": self.name, "size": self.size, "modified": self.source_modified,
                "target": self.target, "copy": self.copy, "leftover": self.leftover,
                "h1": self.h1, "h2": self.h2, "h3": self.h3, "deletable": self.deletable,
                "finished_at": self.finished_at}

    def describe_original(self) -> dict:
        return {"original": self.original, "original_reason": self.original_reason,
                "original_detail": self.original_detail, "recycled": self.recycled}


class _Digest:
    """Takes the blocks of an original. ``start()`` is called before every attempt to read it."""

    def start(self) -> None:
        self.hash = hashlib.sha256()

    def write(self, block) -> None:
        self.hash.update(block)


class _Writer(_Digest):
    """Also writes them to the part file. Its errors are Problems, never mistaken for those of the original."""

    def __init__(self, out, path: str, size: int) -> None:
        self.out, self.path, self.size = out, path, size

    def start(self) -> None:
        super().start()
        with self._errors():
            self.out.seek(0)
            self.out.truncate()

    def write(self, block) -> None:
        super().write(block)
        with self._errors():
            view = memoryview(block)
            while view:
                written = self.out.write(view)
                if not written:
                    raise OSError(errno.ENOSPC, "nothing written")
                view = view[written:]

    @contextmanager
    def _errors(self):
        try:
            yield
        except OSError as exc:
            raise _target_problem(exc, self.path, self.size) from exc


# ---------------------------------------------------------------- originals
class _Drive:
    """Originals on a drive of the PC."""

    failing = 0

    def __init__(self, run: "TransferRun", source) -> None:
        self.run, self.source = run, source
        self.serial = volume_serial(source.path)
        self.state: tuple = ()

    def close(self) -> None:
        pass

    def _check_there(self) -> None:
        """An error may be about the drive and not about the file."""
        if not os.path.isdir(self.source.path) or volume_serial(self.source.path) != self.serial:
            raise SourceGone()

    def find(self, f: TransferFile) -> None:
        path = os.path.join(self.source.path, *f.path.split("/"))
        try:
            check_path(path)
            check_local_drive(path)
        except (PathError, PlanError) as exc:
            raise Problem("not_local", exc, "skipped") from None
        st = self._lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise Problem("not_a_file", status="skipped")  # e.g. a link by now
        if st.st_size != f.size or (f.modified is not None and abs(st.st_mtime - f.modified) > 0.001):
            raise Problem("file_changed", status="skipped")
        self.state = _state(st)
        f.source_path, f.source_modified, f.source_mtime_ns = path, st.st_mtime, st.st_mtime_ns
        f.source_state = self.state
        if on_phone(path):
            f.doubt = "on_phone"

    def _lstat(self, path: str) -> os.stat_result:
        try:
            return os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            self._check_there()
            raise Problem("file_missing", status="skipped") from None
        except OSError as exc:
            self._check_there()
            raise Problem("read_error", exc) from exc

    def is_original(self, f: TransferFile, path: str) -> bool:
        """Is ``path`` the original itself: the same folder, a hard link, behind a junction or ``subst``?"""
        try:
            return (os.path.samefile(f.source_path, path)
                    or os.path.normcase(os.path.realpath(f.source_path)) == os.path.normcase(os.path.realpath(path)))
        except FileNotFoundError:  # a link that leads nowhere
            return False

    def read(self, f: TransferFile, sink: _Digest) -> str:
        """The SHA-256 of the original, which is the one :meth:`find` found, before and after."""
        sink.start()
        got = 0
        try:
            with open(f.source_path, "rb", buffering=0) as file:
                while block := file.read(CHUNK):
                    self.run.tick(len(block))
                    got += len(block)
                    sink.write(block)
        except OSError as exc:
            self._check_there()
            raise Problem("source_locked" if isinstance(exc, PermissionError) else "read_error", exc) from exc
        if got != f.size or _state(self._lstat(f.source_path)) != self.state:
            raise Problem("source_changed", f"{got} of {f.size} bytes")
        return sink.hash.hexdigest()


class _Phone:
    """Originals on a phone. Its session stays open during the run, but :data:`wpd.LOCK` is only
    held while a file is looked up and read: previews have their turn in between.

    Objects are only found by their path, in the session that reads them. A new session
    starts without any ids, those of the last one may belong to other files.
    """

    def __init__(self, run: "TransferRun", source) -> None:
        self.run, self.source = run, source
        self.session: PhoneSession | None = None
        self.files = PhoneFiles()
        self.failing = 0  # files in a row

    def close(self) -> None:
        session, self.session = self.session, None
        if session is not None:
            session.__exit__()

    def _open(self) -> None:
        self.close()
        self.files = PhoneFiles()
        for attempt in range(2):
            session = PhoneSession(self.source)
            try:
                session.__enter__()
                self.session = session
                return
            except Exception as exc:  # noqa: BLE001 - COM errors
                log.info("could not open %s: %s", one_line(self.source.name), one_line(exc))
                if not attempt:
                    self.run.pause(OPEN_PAUSE)
        raise SourceGone()

    def _access(self, f: TransferFile, action):
        """``action(dev, object)`` with the original. A single error is tried again in a fresh session."""
        with self.run.phone_lock():
            for attempt in range(2):
                if attempt or self.session is None:
                    self._open()
                try:
                    found = self.files.find(self.session.dev, f.path, f.size, self._date(f))
                    if not self.files.unique(f.path, f.size, self._date(f)):
                        f.doubt = "ambiguous"
                    elif f.modified is None or found.modified is None or found.size is None:
                        f.doubt = f.doubt or "no_date"
                    result = action(self.session.dev, found)
                    f.source_modified = found.modified
                    return result
                except NotOnPhoneError as exc:
                    raise Problem(str(exc), status="skipped") from None
                except (Problem, _Cancelled):
                    raise
                except Exception as exc:  # noqa: BLE001 - COM errors: says nothing about the file
                    log.info("reading %s from the phone failed", one_line(f.path), exc_info=True)
                    failure = exc
            self._open()  # still connected?
        self.failing += 1
        raise Problem("incomplete_read" if isinstance(failure, _Incomplete) else "device_error", failure)

    @staticmethod
    def _date(f: TransferFile) -> float | None:
        return f.modified if f.modified is not None else f.source_modified

    def find(self, f: TransferFile) -> None:
        self._access(f, lambda dev, found: None)

    def is_original(self, f: TransferFile, path: str) -> bool:
        return False

    def read(self, f: TransferFile, sink: _Digest) -> str:
        def read(dev, found) -> str:
            sink.start()
            got = 0
            with closing(dev.read(found.id)) as blocks:
                for block in blocks:
                    self.run.tick(len(block))
                    got += len(block)
                    if got > f.size:
                        break
                    sink.write(block)
            if got != f.size:
                raise _Incomplete(f"{got} of {f.size} bytes")
            return sink.hash.hexdigest()

        digest = self._access(f, read)
        self.failing = 0
        return digest


class _Incomplete(Exception):
    """The phone delivered more or less than the file has, without an error."""


# ---------------------------------------------------------------- the run
class TransferRun:
    """Copies and checks ``files``, one after the other, in a background thread."""

    def __init__(self, run_id: str, mode: str, files: list[TransferFile], sources: dict, run_log: RunLog) -> None:
        self.id, self.mode, self.files, self.sources, self.log = run_id, mode, files, sources, run_log
        self.state = "pending"  # pending | running | done | cancelled | error
        self.error: str | None = None
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.current: TransferFile | None = None
        self.phase: str | None = None  # comparing | copying | verifying | second_read
        self.phase_bytes = 0
        self.total = sum(f.weight for f in files)
        self._done = 0        # weight of the finished files
        self._file_bytes = 0  # read for the current one
        self._origins: dict[str, _Drive | _Phone] = {}
        self._cancel, self._abort = threading.Event(), threading.Event()
        self._lock = threading.Lock()  # counts and revisions
        self._counts = dict.fromkeys(STATUSES, 0)
        self._bytes = dict.fromkeys(STATUSES, 0)
        self._deletable: dict[str, list[int]] = {}  # source id -> [files, bytes]
        self.deletion: Deletion | None = None  # the last one
        self.revision = 0
        for f in files:
            self._counts[f.status] += 1
            self._bytes[f.status] += f.size
            if f.status != "waiting":
                self._done += f.weight
            self.revision += 1
            f.revision = self.revision

    # -- control
    @property
    def finished(self) -> bool:
        return self.state in ("done", "cancelled", "error")

    def cancel(self, now: bool = False) -> None:
        """End after the current file, or with ``now`` in the middle of it."""
        if now:
            self._abort.set()
        self._cancel.set()

    def tick(self, count: int) -> None:
        """``count`` more bytes were read."""
        self.phase_bytes += count
        self._file_bytes += count
        if self._abort.is_set():
            raise _Cancelled()

    def _begin(self, phase: str) -> None:
        self.phase, self.phase_bytes = phase, 0
        self.tick(0)

    def pause(self, seconds: float) -> None:
        if self._abort.wait(seconds):
            raise _Cancelled()

    @contextmanager
    def phone_lock(self):
        while not wpd.LOCK.acquire(timeout=0.2):  # e.g. a preview is being transferred
            self.tick(0)
        try:
            yield
        finally:
            wpd.LOCK.release()

    # -- results
    def _set(self, f: TransferFile, status: str, reason: str | None = None, detail: str = "") -> None:
        with self._lock:
            self._counts[f.status] -= 1
            self._bytes[f.status] -= f.size
            f.status, f.reason, f.detail = status, reason, detail
            self._counts[status] += 1
            self._bytes[status] += f.size
            if status not in ("waiting", "running"):
                self._done += f.weight
                self._file_bytes = 0
            if f.deletable:
                entry = self._deletable.setdefault(f.source, [0, 0])
                entry[0] += 1
                entry[1] += f.size
            self.revision += 1
            f.revision = self.revision

    def _conclude(self, files: list[TransferFile], status: str, reason: str | None, detail: str = "") -> None:
        """The result of ``files``: first into the log, then visible."""
        if not files:
            return
        now = time.time()
        for f in files:
            f.finished_at = now
        result = {"status": status, "reason": reason, "detail": detail}
        try:
            self.log.add(*({"event": "file", **f.describe(), **result} for f in files))
        except Exception as exc:
            for f in files:
                f.deletable = False  # nothing proves the copy
                self._set(f, status, reason or ("log_not_writable" if isinstance(exc, LogError)
                                                else "unexpected_error"), detail)
            raise
        for f in files:
            self._set(f, status, reason, detail)

    def _waiting(self, source_id: str | None = None) -> list[TransferFile]:
        return [f for f in self.files if f.status == "waiting" and source_id in (None, f.source)]

    # -- the thread
    def run(self) -> None:
        self.started_at = time.time()
        self.state = "running"
        state, error = "done", None
        try:
            for f in self.files:
                if self._cancel.is_set():
                    break
                if f.status == "waiting":
                    self._process(f)
            if any(f.status in ("waiting", "not_processed") for f in self.files):
                state = "cancelled"
        except LogError:
            state, error = "error", "log_not_writable"
        except Exception:  # noqa: BLE001 - reported in the status
            log.exception("the transfer run %s failed", self.id)
            state, error = "error", "unexpected_error"
        self.current = self.phase = None
        self.finished_at = time.time()
        try:
            rest = [f for f in self.files if f.status in ("waiting", "running")]
            for f in rest:
                f.deletable = False
            try:
                self._conclude(rest, "not_processed", error or "cancelled")
                self.log.add({"event": "end", "state": state, "error": error, "counts": self._counts,
                              "parts_left": self.parts_left()})
            except LogError:
                state, error = "error", error or "log_not_writable"
        except Exception:  # noqa: BLE001
            log.exception("the transfer run %s could not be concluded", self.id)
            state, error = "error", error or "unexpected_error"
        self.log.close()
        log.info("transfer run %s (%s): %s, %s", self.id, self.mode, f"{state} ({error})" if error else state,
                 ", ".join(f"{count} {status}" for status, count in self._counts.items() if count))
        self.error = error
        self.state = state
        for origin in self._origins.values():  # last: has to wait while a preview uses the phone
            origin.close()

    @staticmethod
    def _is_part(path: str | None) -> bool:
        return path is not None and path.endswith(".part") and os.path.basename(path).startswith(".ssw-")

    def parts_left(self) -> int:
        return sum(self._is_part(f.leftover) for f in self.files)

    def _process(self, f: TransferFile) -> None:
        """One file, whatever happens. Only LogError gets out."""
        self.phase, self.phase_bytes = None, 0
        self.current = f
        self._set(f, "running")
        origin = None
        gone = False
        detail = ""
        try:
            origin = self._origin(f.source)
            status = self._transfer(f, origin)
            if self.mode == "move" and f.source_type == "mtp":
                gone = not self._read_again(f, origin)
            reason = self._judge(f)
        except _Cancelled:
            status, reason = "not_processed", "cancelled"
        except SourceGone:
            status, reason, gone = "failed", "source_disconnected", True
        except Problem as problem:
            status, reason, detail = problem.status, problem.reason, problem.detail
        except LogError:
            self._set(f, "not_processed", "log_not_writable")
            raise
        except Exception as exc:  # noqa: BLE001 - the next file may work
            log.exception("transferring %s failed", one_line(f.path))
            status, reason, detail = "failed", "unexpected_error", one_line(repr(exc))
        self._conclude([f], status, reason, detail or f.detail)
        if gone:
            self._conclude(self._waiting(f.source), "skipped", "source_disconnected")
        elif origin is not None and origin.failing >= DEVICE_ERRORS:
            self._conclude(self._waiting(f.source), "skipped", "device_error")

    def _origin(self, source_id: str) -> _Drive | _Phone:
        origin = self._origins.get(source_id)
        if origin is None:
            source = self.sources[source_id]
            origin = self._origins[source_id] = (_Phone if source.type == "mtp" else _Drive)(self, source)
        return origin

    # -- one file
    def _transfer(self, f: TransferFile, origin: _Drive | _Phone) -> str:
        """Until there is a checked copy: "copied" or "already_saved"."""
        self._begin("comparing")
        try:
            check_path(f.target)
            check_pc_folder(f.target)
        except (PathError, PlanError) as exc:
            raise _refused(exc, "skipped") from None
        if not os.path.isdir(f.target):
            raise Problem("target_missing")
        origin.find(f)
        number, candidates = self._taken(f, origin)
        if candidates:
            f.h1 = origin.read(f, _Digest())
        for path in candidates:
            checked = self._digest_existing(path)
            if checked is not None and checked[0] == f.h1:
                f.h2, f.copy_state = checked
                f.copy = path
                return "already_saved"
        self._copy(f, origin, number)
        return "copied"

    def _taken(self, f: TransferFile, origin: _Drive | _Phone) -> tuple[int, list[str]]:
        """``Name.ext``, ``Name (1).ext`` ... up to the first free one: (its number, those that may be the copy)."""
        candidates = []
        for number in itertools.count():
            path = os.path.join(f.target, numbered(f.name, number))
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                return number, candidates
            except OSError as exc:
                raise _target_problem(exc, path) from exc
            try:
                original = origin.is_original(f, path)
            except OSError as exc:
                raise _target_problem(exc, path, other="read_error") from exc
            if original:  # "already saved" in itself: deleting the original would delete the only copy
                raise Problem("same_file", path, "skipped")
            if stat.S_ISREG(st.st_mode) and st.st_size == f.size:
                candidates.append(path)

    def _digest_existing(self, path: str) -> tuple[str, tuple] | None:
        """(SHA-256, state) of a file in the target folder, None if it cannot be compared."""
        self._begin("comparing")
        try:
            return self._digest(path)
        except (OSError, Problem) as exc:
            log.info("%s cannot be compared: %s", one_line(path), one_line(exc))
            return None

    def _digest(self, path: str) -> tuple[str, tuple]:
        """(SHA-256, state) of a file as it is on the disk."""
        before = _state(os.lstat(path))
        digest = hashlib.sha256()
        with closing(read_unbuffered(path)) as blocks:
            for block in blocks:
                digest.update(block)
                self.tick(len(block))
        if _state(os.lstat(path)) != before:
            raise Problem("copy_changed")
        return digest.hexdigest(), before

    def _copy(self, f: TransferFile, origin: _Drive | _Phone, number: int) -> None:
        self._begin("copying")
        if _free(f.target) < f.size:
            raise (Problem("insufficient_space") if os.path.isdir(f.target) else Problem("target_missing"))
        compared, f.h1 = f.h1, None
        part = os.path.join(f.target, f".ssw-{self.id}-{f.nr}.part")
        self.log.add({"event": "part", "nr": f.nr, "part": part, "volume": volume_serial(f.target)})
        created = False
        try:
            with open(part, "xb", buffering=0) as out:  # part file in the target folder, must be new
                created = True
                f.h1 = origin.read(f, _Writer(out, part, f.size))
                os.fsync(out.fileno())
            if compared not in (None, f.h1):
                raise Problem("source_changed", "another content than a moment ago")
            self._set_date(f, part)
            written = _state(os.lstat(part))
            copy = self._rename(f, part, number)
            created = False
        except OSError as exc:
            raise _target_problem(exc, part, f.size) from exc
        finally:
            if created and not _remove_own(part):
                f.leftover = part
        self._verify(f, copy, written)

    @staticmethod
    def _set_date(f: TransferFile, part: str) -> None:
        mtime_ns = f.source_mtime_ns
        if mtime_ns is None and f.source_modified is not None:
            mtime_ns = round(f.source_modified * 1000) * 1_000_000
        if mtime_ns is None:
            return
        try:
            os.utime(part, ns=(mtime_ns, mtime_ns))
        except (OSError, OverflowError, ValueError) as exc:  # e.g. before 1601: no reason to do without the copy
            log.warning("the date of %s cannot be kept", one_line(f.path), exc_info=True)
            f.detail = one_line(f"date not kept: {exc}")

    @staticmethod
    def _rename(f: TransferFile, part: str, number: int) -> str:
        """The part file gets its name, the next free one if someone was faster."""
        for n in itertools.count(number):
            copy = os.path.join(f.target, numbered(f.name, n))
            try:
                _patiently(lambda: _rename_new(part, copy))
                return copy
            except FileExistsError:
                continue
            except OSError as exc:
                raise _target_problem(exc, copy, f.size) from exc

    def _verify(self, f: TransferFile, copy: str, written: tuple) -> None:
        """H2. A copy that is not proven to be right does not stay, unless someone else changed it.

        ``written``: the state of the part file before it got its name. On FAT that may change the file id,
        then only the content can tell whose file it is, and a wrong one stays.
        """
        state = None  # of the copy, if it is certainly the own one
        proven = False
        try:
            found = _state(os.lstat(copy))
            if found[2:] != written[2:]:
                raise Problem("copy_changed")
            if found == written:
                state = found
            self._begin("verifying")
            f.h2, checked = self._digest(copy)
            if checked != found:
                raise Problem("copy_changed")
            if f.h2 != f.h1:
                raise Problem("copy_changed" if state is None else "mismatch")
            f.copy, f.copy_state = copy, checked
            proven = True
        except OSError as exc:
            raise _target_problem(exc, copy, other="verify_error") from exc
        finally:
            if not proven and not (state is not None and _remove_own(copy, state)):
                f.leftover = copy

    def _read_again(self, f: TransferFile, origin: _Drive | _Phone) -> bool:
        """H3. Whatever goes wrong here, the copy is fine and the original stays; False: phone gone."""
        try:
            self._begin("second_read")
            f.h3 = origin.read(f, _Digest())
            if f.h3 != f.h1:
                f.doubt = "second_read_differs"
        except _Cancelled:
            f.doubt = "second_read_cancelled"
        except SourceGone:
            f.doubt, f.detail = "second_read_failed", "source_disconnected"
            return False
        except Problem as problem:
            f.doubt = "second_read_failed"
            f.detail = ": ".join(filter(None, (problem.reason, problem.detail)))
        except Exception as exc:  # noqa: BLE001
            log.exception("reading %s again failed", one_line(f.path))
            f.doubt, f.detail = "second_read_failed", one_line(repr(exc))
        return True

    def _judge(self, f: TransferFile) -> str | None:
        """Decides whether the original of a saved file could be deleted; the reason if not."""
        if self.mode != "move":
            return None
        if f.source_type == "mtp":
            if f.doubt is None and not f.size:
                f.doubt = "empty_file"  # nothing to gain, and phones report 0 for sizes they do not know
            proven = f.h1 is not None and f.h1 == f.h2 == f.h3
        else:
            proven = f.h1 is not None and f.h1 == f.h2
        f.deletable = proven and f.doubt is None
        return None if f.deletable else f.doubt or "not_proven"

    # -- for the API
    def status(self) -> dict:
        """Small, whatever the number of files: asked for every second."""
        with self._lock:
            current = self.current
            done = self._done + (min(self._file_bytes, current.weight) if current is not None else 0)
            counts, sizes = dict(self._counts), dict(self._bytes)
            deletable = [{"source": source_id, "name": self.sources[source_id].name,
                          "type": self.sources[source_id].type, "files": files, "bytes": size}
                         for source_id, (files, size) in self._deletable.items()]
            revision = self.revision
        deletion = self.deletion
        return {
            "id": self.id, "mode": self.mode, "state": self.state, "error": self.error,
            "cancelling": None if self.finished or not self._cancel.is_set()
            else "now" if self._abort.is_set() else "after_file",
            "started_at": self.started_at, "finished_at": self.finished_at,
            "files": len(self.files), "files_done": len(self.files) - counts["waiting"] - counts["running"],
            "bytes": self.total, "bytes_done": min(done, self.total),
            "counts": counts, "sizes": sizes,
            "current": None if current is None else {
                "nr": current.nr, "name": current.name, "path": current.path, "source": current.source,
                "source_name": current.source_name, "target": current.target, "size": current.size,
                "phase": self.phase, "bytes": min(self.phase_bytes, current.size)},
            "deletable": {"files": sum(d["files"] for d in deletable), "bytes": sum(d["bytes"] for d in deletable),
                          "sources": deletable},
            "deletion": deletion.status() if deletion is not None else None,
            "revision": revision,
        }

    def changes(self, since: int, limit: int) -> dict:
        """The files that changed after the revision ``since``, the oldest change first."""
        with self._lock:
            changed = sorted((f for f in self.files if f.revision > since), key=lambda f: f.revision)
            files = [{**f.describe(), **f.describe_original()} for f in changed[:limit]]
            revision = changed[:limit][-1].revision if files else self.revision
        return {"run": self.id, "revision": revision, "more": len(changed) > limit, "files": files}


# ---------------------------------------------------------------- deleting the originals
def parse_confirmation(body: bytes) -> list[int]:
    """The numbers of the files in ``{"confirm": "L\u00d6SCHEN", "files": [1, 2]}``, and nothing but exactly that."""
    def once(pairs: list[tuple]) -> dict:
        if len(dict(pairs)) != len(pairs):
            raise ValueError("a field twice")
        return dict(pairs)

    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=once)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or data.keys() != {"confirm", "files"}:
        raise TransferError("invalid_request", "Exactly the fields confirm and files are needed", 400)
    if not isinstance(data["confirm"], str) or data["confirm"] != CONFIRMATION:
        raise TransferError("not_confirmed", "Deleting was not confirmed", 400)
    files = data["files"]
    if not isinstance(files, list) or not files or any(type(nr) is not int for nr in files) or (
            len(set(files)) != len(files)):
        raise TransferError("invalid_request", "files must be a list of different numbers", 400)
    return files


def _by_source(files: list[TransferFile]) -> dict[str, list[TransferFile]]:
    """In the order in which they are deleted: a phone is only opened once."""
    groups: dict[str, list[TransferFile]] = {}
    for f in sorted(files, key=lambda f: f.nr):
        groups.setdefault(f.source, []).append(f)
    return groups


def _check_copy(f: TransferFile) -> None:
    """The copy is there and exactly the one that was checked (device, file id, size, date)."""
    try:
        st = os.lstat(f.copy)
    except (FileNotFoundError, NotADirectoryError):
        raise Problem("copy_missing") from None
    except OSError as exc:
        raise Problem("copy_unreadable", exc) from None
    if not stat.S_ISREG(st.st_mode) or _state(st) != f.copy_state:
        raise Problem("copy_changed")


@contextmanager
def _copy_held(f: TransferFile):
    """The checked copy, which nobody can change, rename or delete until the end of the block."""
    try:
        check_path(f.copy)
        check_pc_folder(f.copy)
        fd = _patiently(lambda: _hold(f.copy))
    except (FileNotFoundError, NotADirectoryError):
        raise Problem("copy_missing") from None
    except (OSError, PathError, PlanError) as exc:
        raise Problem("on_phone" if getattr(exc, "code", None) == "on_phone" else "copy_unreadable", exc) from None
    try:
        _check_copy(f)  # after opening it: the path cannot lead to another file any more
        yield
    finally:
        try:
            os.close(fd)
        except OSError:  # its drive is gone
            log.info("could not close %s", one_line(f.copy), exc_info=True)


class _ToBin:
    """Originals on a drive of the PC: one after the other into the recycle bin."""

    def __init__(self, drive: _Drive) -> None:
        self.drive = drive
        self.over: str | None = None  # why the other originals of this source are not tried
        self.asked = False            # Windows may have done something to the current one

    def turn(self):
        return nullcontext()

    def finish(self) -> None:
        pass

    def find(self, f: TransferFile) -> None:
        """The original is still the plain file that was read, and not the copy."""
        path = f.source_path
        try:
            check_path(path)
            check_pc_folder(path)
        except (PathError, PlanError) as exc:
            raise _refused(exc) from None
        st = self.drive._lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise Problem("not_a_file")
        if _state(st) != f.source_state:
            raise Problem("file_changed")
        try:
            same = self.drive.is_original(f, f.copy)
        except OSError as exc:
            raise Problem("read_error", exc) from None
        if same:
            raise Problem("same_file", f.copy)

    def delete(self, f: TransferFile) -> tuple[str, str | None, str]:
        """(original, reason, detail)"""
        path = f.source_path
        problem = _bin_state(path).problem(path, f.size)
        if problem is not None:
            raise problem
        self.asked = True
        done = _shell_recycle(path, f.source_state)
        detail = ", ".join(filter(None, (done.refused, done.error)))
        try:
            gone = _state(os.lstat(path))[:2] != f.source_state[:2]  # a new file with the name is not the original
        except (FileNotFoundError, NotADirectoryError):
            gone = True
        except OSError as exc:
            return "unconfirmed", "read_error", one_line(exc)
        if not gone:
            return "kept", "no_recycle_bin" if done.refused == "not_recycled" else "recycle_failed", detail
        if self._in_bin(f, done.item):
            f.recycled = done.item
            return ("recycled", None, "") if done.error is None else ("unconfirmed", "recycle_failed", detail)
        try:
            self.drive._check_there()
        except SourceGone:
            self.over = "source_disconnected"
            return "unconfirmed", "source_disconnected", detail
        return "deleted_permanently", "not_in_recycle_bin", detail

    @staticmethod
    def _in_bin(f: TransferFile, item: str | None) -> bool:
        if not item:
            return False
        try:
            st = os.lstat(item)
        except OSError:
            return False
        return stat.S_ISREG(st.st_mode) and (st.st_size, st.st_mtime_ns) == (f.size, f.source_mtime_ns)


class _OnPhone:
    """Originals on a phone: deleted for good, one object per call.

    The session that can write is only opened for this and closed before the results are checked in a
    normal one. It stays open from one original to the next, because looking a file up means listing its
    folder, which takes many seconds for thousands of photos; :data:`wpd.LOCK` is released in between.
    Ids are only used in the session that listed them. After an error the next original starts with a
    new session and a new search, and nothing is asked to be deleted twice.
    """

    def __init__(self, deletion: "Deletion", source) -> None:
        self.deletion, self.source = deletion, source
        self.over: str | None = None
        self.asked = False
        self.failing = 0  # originals in a row
        self.called: list[TransferFile] = []  # the phone was asked to delete them
        self._dev = self._found = None
        self._opened = ExitStack()
        self._files = PhoneFiles()

    @contextmanager
    def turn(self):
        while not wpd.LOCK.acquire(timeout=0.2):  # e.g. a preview is being transferred
            if self.deletion.cancelling:
                raise _Cancelled()
        try:
            yield
        finally:
            wpd.LOCK.release()
            time.sleep(TURN)

    def _close(self) -> None:
        self._dev = self._found = None
        self._files = PhoneFiles()
        try:
            self._opened.close()
        except Exception:  # noqa: BLE001 - an unplugged phone cannot be closed either
            log.debug("closing %s failed", one_line(self.source.name), exc_info=True)

    def _open(self) -> None:
        for attempt in range(2):
            try:
                self._dev = self._opened.enter_context(self.source.open_for_delete())
                return
            except Exception as exc:  # noqa: BLE001 - COM errors
                log.info("could not open %s for deleting: %s", one_line(self.source.name), one_line(exc))
                if wpd.hresult(exc) in wpd.DELETING_REFUSED:
                    self.over = "phone_refuses"
                    raise Problem("phone_refuses", exc) from None
                if not attempt:
                    time.sleep(OPEN_PAUSE)
        raise SourceGone()

    def _failed(self) -> None:
        self._close()
        self.failing += 1
        if self.failing >= DELETE_ERRORS:
            self.over = "device_error"

    def find(self, f: TransferFile) -> None:
        """Only by its path, in this session; the only one that fits, with size and date as when it was read."""
        for _ in range(2):  # nothing is deleted here: the session may just have ended since the last original
            if self._dev is None:
                self._open()
            try:
                self._found = self._files.find_only(self._dev, f.path, f.size, f.source_modified)
                return
            except NotOnPhoneError as exc:
                raise Problem(str(exc)) from None
            except Exception as exc:  # noqa: BLE001 - COM errors: says nothing about the file
                log.info("looking up %s failed", one_line(f.path), exc_info=True)
                failure = exc
                self._close()
        self._failed()
        raise Problem("device_error", failure)

    def delete(self, f: TransferFile) -> tuple[str, str | None, str]:
        found, self._found = self._found, None
        self.asked = True
        try:
            confirmed = self._dev.delete_object(found.id, found)  # an original with a checked copy, for good
        except wpd.NotDeletedError as exc:
            self.asked = False
            if exc.reason == "device_error":
                self._failed()
            raise Problem(exc.reason, exc.detail) from None
        except Exception as exc:  # noqa: BLE001 - COM errors: it may be deleted or not
            log.warning("deleting %s from the phone failed", one_line(f.path), exc_info=True)
            self.called.append(f)
            detail = Problem("", exc).detail
            if wpd.hresult(exc) in wpd.DELETING_REFUSED:
                self.over = "phone_refuses"
                return "kept", "phone_refuses", detail
            self._failed()
            return "unconfirmed", "device_error", detail
        self.failing = 0
        self.called.append(f)
        return "checking", None, "" if confirmed else "no result for this file"

    def finish(self) -> None:
        """Closes the session that can write, and looks in a normal one what is really gone."""
        with wpd.LOCK:
            self._close()
        if not self.called:
            return
        folders: dict[str, list[TransferFile]] = {}
        for f in self.called:
            folders.setdefault(f.path.rpartition("/")[0], []).append(f)
        phone, opened, files = PhoneSession(self.source), False, PhoneFiles()
        for attempt in range(2):
            try:
                with wpd.LOCK:
                    phone.__enter__()
                opened = True
                break
            except Exception as exc:  # noqa: BLE001 - COM errors
                log.info("could not open %s: %s", one_line(self.source.name), one_line(exc))
                if not attempt:
                    time.sleep(OPEN_PAUSE)
        try:
            for folder, deleted in folders.items():
                listing, problem = None, "source_disconnected"
                if opened:
                    try:
                        with wpd.LOCK:
                            listing = files.list_all(phone.dev, folder)
                    except Exception:  # noqa: BLE001 - says nothing about the files
                        log.info("listing %s again failed", one_line(folder), exc_info=True)
                        problem = "check_failed"
                self.deletion.conclude("delete_checked", [
                    (f, *self._checked(f, listing, problem)) for f in deleted])
        finally:
            with wpd.LOCK:
                phone.__exit__()

    @staticmethod
    def _checked(f: TransferFile, listing, problem: str) -> tuple[str, str | None, str]:
        """(original, reason, detail). Only what the phone did not object to and what is not listed any
        more is deleted: after an error a phone may list only a part of its files for a while."""
        presence = listing.presence(f.path.rpartition("/")[2], f.size, f.source_modified) if listing else None
        reason, detail = f.original_reason, f.original_detail
        if f.original == "checking":
            if presence == "gone":
                return "deleted", reason, detail
            if presence == "there":
                return "still_there", reason, detail
            return "unconfirmed", reason or ("file_changed" if presence == "changed" else problem), detail
        if presence == "gone":
            return "unconfirmed", "gone_after_error", detail
        if presence == "there" and f.original == "unconfirmed":
            return "still_there", reason, detail
        return f.original, reason, detail


class Deletion:
    """Deletes the originals of ``files`` of a finished run, one after the other, in a background thread.

    The caller made sure that the user wants that and that all of them are ``deletable``. ``run_log`` is
    the log of the run, opened again: without a line in it no original is touched.
    """

    def __init__(self, run: TransferRun, files: list[TransferFile], sources: dict, run_log: RunLog) -> None:
        self.run_, self.files, self.sources, self.log = run, files, sources, run_log
        self.state = "running"  # running | done | cancelled | error
        self.error: str | None = None  # log_not_writable | deleted_permanently | copy_lost | unexpected_error
        self.phase = "deleting"  # deleting | checking
        self.started_at = time.time()
        self.finished_at: float | None = None
        self.current: TransferFile | None = None
        self.bytes = sum(f.size for f in files)
        self._counts, self._sizes = dict.fromkeys(ORIGINALS, 0), dict.fromkeys(ORIGINALS, 0)
        self._counts["waiting"], self._sizes["waiting"] = len(files), self.bytes
        self._recycled: set[tuple] = set()  # device and file id
        self._cancel = threading.Event()

    @property
    def finished(self) -> bool:
        return self.state != "running"

    @property
    def cancelling(self) -> bool:
        return self._cancel.is_set()

    def cancel(self) -> None:
        """End after the current file."""
        self._cancel.set()

    # -- results
    def _set(self, f: TransferFile, original: str, reason: str | None = None, detail: str = "") -> None:
        with self.run_._lock:
            self._counts[f.original] -= 1
            self._sizes[f.original] -= f.size
            f.original, f.original_reason, f.original_detail = original, reason, detail
            self._counts[original] += 1
            self._sizes[original] += f.size
            self.run_.revision += 1
            f.revision = self.run_.revision

    def _write(self, *events: dict) -> bool:
        """False: not on the disk, and nothing may be deleted any more."""
        try:
            self.log.add(*events)
            return True
        except LogError:
            self.error = self.error or "log_not_writable"
            return False

    def conclude(self, event: str, results: list[tuple]) -> None:
        """(file, original, reason, detail) each: into the log, then visible, even if the log failed."""
        if results:
            self._write(*({"event": event, "nr": f.nr, "original": original, "reason": reason, "detail": detail,
                           "recycled": f.recycled} for f, original, reason, detail in results))
        for result in results:
            self._set(*result)

    # -- the thread
    def run(self) -> None:
        try:
            with self.run_._lock:
                for f in self.files:
                    f.original, f.original_reason, f.original_detail = "waiting", None, ""
                    self.run_.revision += 1
                    f.revision = self.run_.revision
            for source_id, files in _by_source(self.files).items():
                self._delete_all(files, _OnPhone(self, self.sources[source_id]) if files[0].source_type == "mtp"
                                 else _ToBin(self.run_._origins[source_id]))
        except Exception:  # noqa: BLE001 - reported in the status
            log.exception("deleting the originals of the run %s failed", self.run_.id)
            self.error = self.error or "unexpected_error"
        self.current = None
        state = "done"
        try:
            rest = [f for f in self.files if f.original == "waiting"]
            if rest:
                state = "cancelled"
            self.conclude("delete", [(f, "kept", "stopped" if self.error else "cancelled", "") for f in rest])
            self.conclude("delete", [(f, "unconfirmed", "unexpected_error", f.original_detail) for f in self.files
                                     if f.original in UNFINISHED])
            self._write({"event": "delete_end", "state": "error" if self.error else state, "error": self.error,
                         "counts": self._counts, "parts_left": self.run_.parts_left()})
        except Exception:  # noqa: BLE001
            log.exception("deleting the originals of the run %s could not be concluded", self.run_.id)
            self.error = self.error or "unexpected_error"
        self.log.close()
        self.finished_at = time.time()
        if self.error:
            state = "error"
        log.log(logging.ERROR if self.error else logging.INFO, "originals of the run %s: %s, %s", self.run_.id,
                f"{state} ({self.error})" if self.error else state,
                ", ".join(f"{count} {original}" for original, count in self._counts.items() if count))
        self.state = state

    def _delete_all(self, files: list[TransferFile], place: _ToBin | _OnPhone) -> None:
        """The originals of one source."""
        try:
            for nr, f in enumerate(files):
                if self.error or self.cancelling:
                    break
                if place.over:
                    self.conclude("delete", [(f, "kept", place.over, "") for f in files[nr:]])
                    break
                try:
                    with place.turn():
                        self._delete(f, place)
                except _Cancelled:
                    break
        finally:
            self.current, self.phase = None, "checking"
            place.finish()
            self.phase = "deleting"

    def _delete(self, f: TransferFile, place: _ToBin | _OnPhone) -> None:
        """One original. In this order: log, copy, original, deleting, copy, log."""
        if not self._write({"event": "delete_begin", "nr": f.nr, "source": f.source, "path": f.path, "size": f.size,
                            "modified": f.source_modified, "copy": f.copy, "h1": f.h1}):
            return
        f.tried = True
        self.current = f
        self._set(f, "deleting")
        place.asked = False
        original, reason, detail = "kept", None, ""
        try:
            with _copy_held(f):
                place.find(f)
                original, reason, detail = place.delete(f)
                try:
                    _check_copy(f)
                except Problem as problem:  # nothing can do that but a drive that is unplugged
                    self.error = "copy_lost"
                    reason, detail = "copy_lost", problem.reason
        except SourceGone:
            reason = place.over = "source_disconnected"
        except Problem as problem:
            reason, detail = problem.reason, problem.detail
            if reason == "copy_missing" and f.copy_state[:2] in self._recycled:
                reason = "last_copy"  # its copy was an original as well
        except Exception as exc:  # noqa: BLE001 - a bug: better stop
            log.exception("deleting %s failed", one_line(f.path))
            self.error = "unexpected_error"
            original, reason, detail = "unconfirmed" if place.asked else "kept", "unexpected_error", one_line(repr(exc))
        if original == "deleted_permanently":
            self.error = "deleted_permanently"
            log.error("%s is gone, but not in the recycle bin; its copy is %s", one_line(f.source_path),
                      one_line(f.copy))
        elif original == "recycled":
            self._recycled.add(f.source_state[:2])
        self.conclude("delete", [(f, original, reason, detail)])

    # -- for the API
    def status(self) -> dict:
        with self.run_._lock:
            counts, sizes, current = dict(self._counts), dict(self._sizes), self.current
        return {
            "state": self.state, "error": self.error, "phase": None if self.finished else self.phase,
            "cancelling": self.cancelling and not self.finished,
            "started_at": self.started_at, "finished_at": self.finished_at,
            "files": len(self.files), "files_done": len(self.files) - sum(counts[o] for o in UNFINISHED),
            "bytes": self.bytes, "bytes_done": self.bytes - sum(sizes[o] for o in UNFINISHED),
            "counts": counts, "sizes": sizes,
            "current": None if current is None else {
                "nr": current.nr, "name": current.name, "path": current.path, "source": current.source,
                "source_name": current.source_name, "size": current.size},
        }


# ---------------------------------------------------------------- before a run
@dataclass
class Preparation:
    """What a run would do with the current plan."""
    files: list[TransferFile]
    sources: dict
    without_target: int
    drives: list[dict] = field(default_factory=list)
    error: TransferError | None = None

    def describe(self) -> dict:
        waiting = [f for f in self.files if f.status == "waiting"]
        skipped: dict[str, int] = {}
        for f in self.files:
            if f.status != "waiting":
                skipped[f.reason] = skipped.get(f.reason, 0) + 1
        return {"ready": self.error is None,
                "error": None if self.error is None else {
                    "code": self.error.code, "message": self.error.message, **self.error.info},
                "files": len(waiting), "bytes": sum(f.size for f in waiting), "skipped": skipped,
                "without_target": self.without_target, "drives": self.drives}


def _mount_point(folder: str) -> str:
    """The drive (or folder a drive is mounted to) ``folder`` is on."""
    path = os.path.realpath(folder)
    while not os.path.ismount(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    return path


def _sizes(folder: str) -> dict[str, int]:
    """Name -> size of everything in a target folder, folders as -1."""
    found = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            try:
                size = entry.stat(follow_symlinks=False).st_size if entry.is_file(follow_symlinks=False) else -1
            except OSError:
                size = -1
            found[os.path.normcase(entry.name)] = size
    return found


def _may_be_saved(f: TransferFile, existing: dict[str, int]) -> bool:
    """There is a file of this size under the name or a numbered one: it is compared, probably not copied."""
    for number in itertools.count():
        size = existing.get(os.path.normcase(numbered(f.name, number)))
        if size is None:
            return False
        if size == f.size:
            return True


# ---------------------------------------------------------------- target folders
def check_folder_name(name: str) -> None:
    """May a folder be called that? TransferError if not: a name is never shortened or changed instead."""
    def refuse(code: str, message: str):
        raise TransferError(code, message, 400)

    if not name.strip():
        refuse("name_empty", "The name is empty")
    if any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in name):
        refuse("name_control_character", "The name contains control characters")
    if _FORBIDDEN.search(name):
        refuse("name_forbidden_character", 'Not allowed in names: \\ / : * ? " < > |')
    if name.startswith(" "):
        refuse("name_leading_space", "The name starts with a space")
    if name.endswith((".", " ")):  # "." and ".." as well
        refuse("name_trailing", "The name ends with a dot or a space")
    if _RESERVED.fullmatch(name):
        refuse("name_reserved", "Windows uses this name itself")
    if len(name.encode("utf-16-le")) // 2 > MAX_NAME:
        refuse("name_too_long", f"The name is longer than {MAX_NAME} characters")


def _check_folder(path: str) -> None:
    """An existing folder on a local drive that does not belong to Windows; TransferError if not."""
    try:
        check_path(path)
        check_target_format(path)
        check_pc_folder(path)
    except PathError as exc:
        raise TransferError(exc.code, str(exc), 400) from None
    except PlanError as exc:
        raise TransferError("invalid_path" if exc.code == "invalid_target" else exc.code, exc.message, 400) from None
    if not os.path.isdir(path):
        raise TransferError("not_found", "Folder not found", 404)
    try:
        system = any(is_system_dir(p) for way in (Path(path), Path(os.path.realpath(path)))
                     for p in (way, *way.parents) if p.name)  # not the drive itself, which is marked like that
    except OSError as exc:
        raise _folder_error(exc, path) from None
    if system:
        raise TransferError("system_folder", "This folder belongs to Windows", 400)


def _child(parent: str, name: str) -> str:
    """The path of ``name``, which was checked before, in ``parent``."""
    try:
        path = check_target_format(os.path.join(parent, name))
    except PlanError:
        raise TransferError("path_too_long", "The path gets too long", 400) from None
    if on_phone(path):
        raise TransferError("on_phone", "Windows uses this folder for phones", 400)
    return path


def _folder_error(exc: OSError, path: str) -> TransferError:
    """Why the folder ``path`` could not be made."""
    reason = "name_exists" if isinstance(exc, FileExistsError) else _target_problem(exc, path).reason
    code, message, status = {
        "name_exists": ("name_exists", "There is something with this name already", 409),
        "target_missing": ("not_found", "Folder not found", 404),
        "path_too_long": ("path_too_long", "The path gets too long", 400),
        "target_not_writable": ("target_not_writable", "No permission to write here", 403),
        "insufficient_space": ("insufficient_space", "The drive is full", 507),
    }.get(reason, ("folder_error", f"Windows reports: {one_line(exc.strerror or exc)}", 500))
    return TransferError(code, message, status)


def _rename_folder(old: str, new: str) -> None:
    """FileExistsError if the name is taken. ``fotos`` -> ``Fotos`` is no other name for Windows."""
    if os.path.normcase(old) != os.path.normcase(new) and os.path.lexists(new):
        raise FileExistsError(errno.EEXIST, "exists", new)
    _patiently(lambda: os.rename(old, new))  # a folder -> its new name next to it; never replaces on Windows


def _related(a: str, b: str) -> bool:
    """Is one of the folders the other one or above it, however they are spelled?"""
    return any(path_below(x, y) is not None or path_below(y, x) is not None
               for x in {a, os.path.realpath(a)} for y in {b, os.path.realpath(b)})


# ---------------------------------------------------------------- manager
class TransferManager:
    """At most one run or deletion at a time, and no folder is renamed meanwhile that it uses.
    Registers itself as ``media.transfers``."""

    def __init__(self, media: MediaIndexManager, plan: PlanStore) -> None:
        self.media, self.plan = media, plan
        self.folder = media.base / "runs"
        self.run: TransferRun | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()  # starting a run or a deletion, renaming a folder
        media.transfers = self

    def _running(self) -> bool:
        return self.run is not None and not self.run.finished

    def _deleting(self) -> bool:
        return self.run is not None and self.run.deletion is not None and not self.run.deletion.finished

    # -- before a run
    def prepare(self, mode: str) -> Preparation:
        """The only place that decides whether a run can start, for the check and the start."""
        entries = self.plan.entries()
        planned = [e for e in entries if e["target"] is not None]
        prepared = Preparation([], {}, len(entries) - len(planned))
        if planned:
            prepared.sources = {s.id: s for s in self.media.provider.sources()}
            indexed = self._indexed(planned)
            prepared.files = [self._file(nr, e, mode, prepared.sources.get(e["source"]), indexed[e["source"]])
                              for nr, e in enumerate(planned, 1)]
        if self._running():
            prepared.error = TransferError("run_running", "A run is already going on")
        elif self._deleting():
            prepared.error = TransferError("delete_running", "Originals are being deleted")
        elif not planned:
            prepared.error = TransferError("nothing_planned", "No file of the plan has a target folder")
        try:
            self._check_targets(prepared)
        except TransferError as exc:
            prepared.error = prepared.error or exc
        return prepared

    def _indexed(self, planned: list[dict]) -> dict[str, dict[str, list[dict]]]:
        """Source id -> path -> its files in the index; a phone can have several with one name."""
        found: dict[str, dict[str, list[dict]]] = {}
        for entry in planned:
            found.setdefault(entry["source"], {})[entry["path"]] = []
        for source_id, paths in found.items():
            try:
                for row in self.media.media_files(source_id):
                    if row["path"] in paths:
                        paths[row["path"]].append(row)
            except (UnknownSourceError, NotIndexedError):
                pass
            except sqlite3.Error:
                log.warning("unreadable media index of %s", source_id)
        return found

    @staticmethod
    def _file(nr: int, entry: dict, mode: str, source, indexed: dict[str, list[dict]]) -> TransferFile:
        rows = indexed[entry["path"]]
        row = next((r for r in rows if r["size"] == entry["size"]), rows[0] if rows else None)
        f = TransferFile(nr, entry["source"], entry["source_name"],
                         "mtp" if entry["source"].startswith("mtp-") else "local", entry["path"], entry["name"],
                         entry["target"], row["size"] if row else entry["size"], row["mtime"] if row else None)
        f.source_modified = f.modified
        if f.source_type == "mtp" and mode == "move":
            f.reads = 3
        if len(rows) > 1:
            f.doubt = "ambiguous"
        names = f.path.split("/") if f.source_type == "local" else [f.name]
        if row is None:
            f.reason = "not_indexed"
        elif source is None or not source.connected:
            f.reason = "source_disconnected"
        elif not all(valid_name(name) for name in names):
            f.reason = "invalid_name"
        if f.reason is not None:
            f.status, f.finished_at = "skipped", time.time()
        return f

    @staticmethod
    def _check_targets(prepared: Preparation) -> None:
        """Every target folder exists and its drive has room for what is planned there."""
        drives: dict[int, dict] = {}  # by volume, however its folders are spelled
        existing: dict[str, dict[str, int]] = {}
        volumes: dict[str, int] = {}
        for target in dict.fromkeys(f.target for f in prepared.files):
            try:
                check_target_format(target)
                check_pc_folder(target)
                volumes[target] = volume = os.stat(target).st_dev
                existing[target] = _sizes(target)
                free = shutil.disk_usage(target).free
            except PlanError as exc:
                raise TransferError(exc.code, f"{exc.message}: {target}", 400, target=target) from None
            except (FileNotFoundError, NotADirectoryError):
                raise TransferError("target_not_found", f"Target folder not found: {target}", 404,
                                    target=target) from None
            except OSError as exc:
                raise TransferError("target_not_readable", f"Target folder not readable: {target} ({exc})", 409,
                                    target=target) from None
            drive = drives.setdefault(volume, {"drive": _mount_point(target), "files": 0, "needed": 0, "free": free})
            drive["free"] = min(drive["free"], free)
        for f in prepared.files:
            if f.status == "waiting" and not _may_be_saved(f, existing[f.target]):
                drive = drives[volumes[f.target]]
                drive["files"] += 1
                drive["needed"] += f.size
        prepared.drives = [{**d, "enough": d["needed"] <= d["free"]} for d in drives.values()]
        short = [d for d in prepared.drives if not d["enough"]]
        if short:
            text = ", ".join(f"{d['drive']} ({d['needed']} bytes needed, {d['free']} free)" for d in short)
            raise TransferError("insufficient_space", f"Not enough free space on {text}", 507, drives=short)

    def check(self) -> dict:
        return self.prepare("copy").describe()  # the mode only changes how often files are read

    # -- runs
    def start(self, mode: str) -> TransferRun:
        if mode not in MODES:
            raise ValueError(mode)
        with self._lock:
            prepared = self.prepare(mode)
            if prepared.error is not None:
                raise prepared.error
            run_id = secrets.token_hex(16)
            run_log = None
            try:
                run_log = RunLog(self.folder / (run_id + LOG_SUFFIX), new=True)
                run_log.add({"event": "run", "run": run_id, "mode": mode, "app": __version__,
                             "files": len(prepared.files), "bytes": sum(f.size for f in prepared.files)},
                            *({"event": "file", **f.describe()} for f in prepared.files if f.status != "waiting"))
            except (OSError, LogError) as exc:
                log.error("no log, no run: %s", one_line(exc))
                if run_log is not None:
                    run_log.close()
                raise TransferError("log_not_writable", "The log could not be written to the data folder",
                                    500) from None
            run = TransferRun(run_id, mode, prepared.files, prepared.sources, run_log)
            thread = threading.Thread(target=run.run, daemon=True, name="sizeseeker-transfer")
            try:
                thread.start()
            except BaseException:
                run_log.close()
                raise
            self.run, self._thread = run, thread
        return run

    def cancel(self, now: bool = False) -> bool:
        """The run, or deleting its originals, which always ends after the current one."""
        run = self.run
        if run is not None and run.deletion is not None and not run.deletion.finished:
            run.deletion.cancel()
        elif run is not None and not run.finished:
            run.cancel(now)
        else:
            return False
        return True

    def status(self) -> dict:
        run = self.run
        return {"run": run.status() if run is not None else None}

    def changes(self, since: int, limit: int) -> dict:
        run = self.run
        if run is None:
            return {"run": None, "revision": 0, "more": False, "files": []}
        return run.changes(since, limit)

    # -- deleting the originals
    def _moved(self, run_id: str) -> TransferRun:
        """The run, if its originals can be deleted now: the last one since the app started, and done."""
        run = self.run
        if run is None or run_id != run.id:
            raise TransferError("unknown_run", "Originals can only be deleted right after their run", 404)
        if self._running():
            raise TransferError("run_running", "The run is still going on")
        if self._deleting():
            raise TransferError("delete_running", "Originals are being deleted already")
        if run.mode != "move":
            raise TransferError("wrong_mode", "The run only copied, its originals stay")
        if run.state != "done":
            raise TransferError("run_not_done", "The run did not get to its end, its originals stay")
        if run.deletion is not None and run.deletion.error:
            raise TransferError("delete_stopped", "Deleting was stopped because of an error, the other originals stay")
        return run

    def delete(self, run_id: str, body: bytes) -> Deletion:
        """Starts deleting the originals named in ``body``, see :func:`parse_confirmation`. All or nothing:
        TransferError if a single one of them must not be deleted."""
        numbers = parse_confirmation(body)
        with self._lock:
            run = self._moved(run_id)
            files = {f.nr: f for f in run.files}
            refused = [nr for nr in numbers if nr not in files or not files[nr].deletable]
            if refused:
                raise TransferError("not_deletable", "Not all of these files were checked in this run", files=refused)
            refused = [nr for nr in numbers if files[nr].tried]
            if refused:
                raise TransferError("already_tried", "Some of these files were to be deleted before", files=refused)
            chosen = [files[nr] for nr in numbers]
            sources = run.sources
            if any(f.source_type == "mtp" for f in chosen):  # a phone may be at another port by now
                sources = {**sources, **{s.id: s for s in self.media.provider.sources() if s.type == "mtp"}}
            run_log = None
            try:
                run_log = RunLog(self.folder / (run.id + LOG_SUFFIX), new=False)
                run_log.add({"event": "delete_start", "files": sorted(numbers), "bytes": sum(f.size for f in chosen)})
            except (OSError, LogError) as exc:
                log.error("no log, no deleting: %s", one_line(exc))
                if run_log is not None:
                    run_log.close()
                raise TransferError("log_not_writable", "The log could not be written to the data folder",
                                    500) from None
            deletion = Deletion(run, chosen, sources, run_log)
            thread = threading.Thread(target=deletion.run, daemon=True, name="sizeseeker-delete")
            try:
                thread.start()
            except BaseException:
                run_log.close()
                raise
            run.deletion, self._thread = deletion, thread
        return deletion

    def delete_preview(self, run_id: str) -> dict:
        """What would be deleted and how. Only reads and only informs: everything is checked again before
        every single original."""
        run = self._moved(run_id)
        sources, refused = [], []

        def refuse(f: TransferFile, reason: str | None, detail: str) -> None:
            refused.append({"nr": f.nr, "name": f.name, "path": f.path, "source": f.source,
                            "source_name": f.source_name, "size": f.size, "reason": reason, "detail": detail})

        bins: dict[str, BinState] = {}  # by folder
        volumes: dict[str | None, BinState] = {}
        gone: set = set()  # paths and file ids of the originals so far
        for source_id, files in _by_source([f for f in run.files if f.status in SAVED and not f.tried]).items():
            phone = files[0].source_type == "mtp"
            chosen = []
            for f in files:
                if not f.deletable:
                    refuse(f, f.reason, f.detail)
                    continue
                if f.copy_state[:2] in gone:
                    refuse(f, "last_copy", f.copy)
                    continue
                if not phone:
                    path = os.path.normcase(f.source_path)
                    if path in gone:
                        refuse(f, "file_missing", "the same file is in the list twice")
                        continue
                    folder = os.path.dirname(path)
                    if folder not in bins:
                        state = _bin_state(f.source_path)
                        bins[folder] = volumes.setdefault(state.volume, state) if state.volume else state
                    problem = bins[folder].problem(f.source_path, f.size)
                    if problem is not None:
                        refuse(f, problem.reason, problem.detail)
                        continue
                    bins[folder].used += f.size
                    gone |= {path, f.source_state[:2]}
                chosen.append(f)
            if chosen:
                source = run.sources[source_id]
                sources.append({"source": source_id, "name": source.name, "type": source.type,
                                "how": "permanent" if phone else "recycle_bin", "files": len(chosen),
                                "bytes": sum(f.size for f in chosen), "numbers": [f.nr for f in chosen]})
        return {"run": run.id, "files": sum(s["files"] for s in sources), "bytes": sum(s["bytes"] for s in sources),
                "sources": sources, "refused": refused}

    def wait(self, timeout: float = 60) -> None:
        """Until the run or the deletion has ended (tests)."""
        if self._thread is not None:
            self._thread.join(timeout)

    def log_text(self, run_id: str) -> bytes | None:
        """The log of any run, also before the last start of the app; None if there is none."""
        if not RUN_ID.fullmatch(run_id):
            return None
        try:
            return (self.folder / (run_id + LOG_SUFFIX)).read_bytes()
        except FileNotFoundError:
            return None

    # -- target folders
    def create_folder(self, parent: str, name: str) -> dict:
        """Makes exactly one folder, in one that exists."""
        _check_folder(parent)
        check_folder_name(name)
        path = _child(parent, name)
        try:
            os.mkdir(path)  # new target folder, wanted by the user; fails if there is anything with this name
        except OSError as exc:
            raise _folder_error(exc, path) from None
        log.info("created the folder %s", one_line(path))
        return {"path": path, "name": name}

    def rename_folder(self, path: str, name: str) -> dict:
        """Gives a folder another name. Files planned for it or a folder below follow: ``moved`` is their number."""
        _check_folder(path)
        if os.path.dirname(path) == path or os.path.ismount(path):
            raise TransferError("drive_root", "Drives cannot be renamed here", 400)
        if os.path.islink(path) or os.path.isjunction(path):
            raise TransferError("link_folder", "Links cannot be renamed here", 400)
        if _related(path, str(self.media.base.parent)):
            raise TransferError("app_folder", "SizeSeekerWeb keeps its own data there", 400)
        check_folder_name(name)
        new = _child(os.path.dirname(path), name)
        with self._lock:  # a run that starts afterwards finds the new paths in the plan
            if any(_related(path, folder) for folder in self._folders_in_use()):
                raise TransferError("folder_in_use", "Files are being copied or deleted there right now")
            try:
                moved = self.plan.follow_rename(path, new, _rename_folder)
            except PlanError as exc:
                if exc.code == "invalid_target":
                    raise TransferError("path_too_long", "The path of a planned target gets too long", 400) from None
                raise TransferError(exc.code, exc.message, exc.status) from None
            except PermissionError:
                raise TransferError("folder_locked", "Windows refuses that: no permission, or another program uses "
                                    "the folder or a file in it") from None
            except OSError as exc:
                raise (_folder_error(exc, new) if os.path.lexists(path)
                       else TransferError("not_found", "Folder not found", 404)) from None
        log.info("renamed the folder %s to %s, %d planned files", one_line(path), one_line(name), moved)
        return {"path": new, "name": name, "moved": moved}

    def _folders_in_use(self) -> set[str]:
        """Where the run or deletion that is going on reads and writes."""
        if not (self._running() or self._deleting()):
            return set()
        folders = {f.target for f in self.run.files}
        for f in self.run.files:
            source = self.run.sources.get(f.source)
            if f.source_type == "local" and source is not None:
                folders.add(os.path.join(source.path, *f.path.split("/")[:-1]))
        return folders

    # -- part files of runs that broke off
    def clean_up_in_background(self) -> threading.Thread:
        """Called by the app when it starts; a sleeping drive must not hold that up."""
        thread = threading.Thread(target=self.clean_up, daemon=True, name="sizeseeker-transfer-cleanup")
        thread.start()
        return thread

    def clean_up(self) -> None:
        """Removes part files that are still there because the app or the PC was switched off."""
        try:
            names = sorted(os.listdir(self.folder))
        except OSError:
            return
        for name in names:
            run_id = name.removesuffix(LOG_SUFFIX)
            if name == run_id or not RUN_ID.fullmatch(run_id):
                continue
            try:
                self._clean_up(run_id, self.folder / name)
            except Exception:  # noqa: BLE001 - tried again at the next start
                log.warning("could not clean up after the run %s", run_id, exc_info=True)

    @staticmethod
    def _clean_up(run_id: str, path: Path) -> None:
        """Only acts on a log nobody writes to, and keeps it for itself meanwhile."""
        if _log_closed(path):
            return
        try:
            run_log = RunLog(path, new=False)
        except OSError:
            return  # the run is going on, here or in another instance of the app
        with closing(run_log):
            events = read_log(path)
            results = {part: _clean_part(run_id, part, volume) for part, volume in _parts_left(events).items()}
            removed = [part for part, result in results.items() if result == "removed"]
            lines = [{"event": "part_removed", "part": part} for part in removed]
            if "later" not in results.values():
                steps = [e.get("event") for e in events if e.get("event") in ("end", "delete_start", "delete_end")]
                lines.append({"event": "closed", "interrupted": not steps or steps[-1] == "delete_start"})
            if lines:
                run_log.add(*lines)
        for part in removed:
            log.info("removed the unfinished copy %s", one_line(part))


def _parts_left(events: list[dict]) -> dict[str, int | None]:
    """The part files (-> serial number of their volume) that were announced in a log, but neither
    concluded nor removed."""
    left: dict[str, int | None] = {}
    by_nr: dict[int, str] = {}
    for event in events:
        kind, nr, part = event.get("event"), event.get("nr"), event.get("part")
        if kind == "part" and isinstance(part, str) and isinstance(nr, int):
            by_nr[nr] = part
            left[part] = event.get("volume")
        elif kind == "file" and isinstance(nr, int) and nr in by_nr and event.get("leftover") != by_nr[nr]:
            left.pop(by_nr[nr], None)
        elif kind == "part_removed" and isinstance(part, str):
            left.pop(part, None)
    return left


def _clean_part(run_id: str, path: str, volume) -> str:
    """Removes a part file named in the log of this run: "removed", "gone", "refused" or "later" (no drive)."""
    if not re.fullmatch(rf"\.ssw-{run_id}-[0-9]+\.part", os.path.basename(path)):
        return "refused"
    folder = os.path.dirname(path)
    try:
        check_target_format(folder)
    except PlanError:
        return "refused"
    try:
        check_pc_folder(folder)
        if not os.path.isdir(folder) or volume_serial(folder) != volume:
            return "later"
        st = os.lstat(path)
    except PlanError:
        return "later"  # another drive has the letter now, or a link leads to a phone
    except FileNotFoundError:
        return "gone"
    except OSError:
        return "later"
    if not stat.S_ISREG(st.st_mode):
        return "refused"
    return "removed" if _remove_own(path) else "later"
