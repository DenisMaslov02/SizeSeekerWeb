"""Recycle bin, copy and checksum probe (spike, part B of the media gallery).

Can the app know BEFORE it deletes a file on a PC drive whether Windows puts it
into the recycle bin or destroys it, and can it stop the latter? Measured per
drive, with own test files only:

  * what can be read beforehand (drive type, settings and contents of the bin);
  * IFileOperation with a progress sink that only lets an item pass when
    Windows says it is going to be recycled, and what happens without it;
  * the recycled file is found in the bin, restored and compared;
  * os.rename never replaces; reading back past the file cache; a copy of
    1 GiB to the other drive with checksums.

Writes, renames and deletes only in <drive>:\\SizeSeekerWeb-Testlauf, which must
not exist yet and is removed at the end, also after errors. In the recycle bin
only own files are touched, and only to restore them. Settings are only read.

Windows keeps the small info file ($I...) of a restored file in the hidden
folder of the bin. It is not shown as an entry, and this script does not delete
anything there: such leftovers are listed at the end.

With --phone (as often as needed) files are copied from a phone, which is only
read. NOT YET TRIED WITH A REAL PHONE.

Usage:  .venv\\Scripts\\python.exe spikes\\transfer_probe.py [--drives C J]
        .venv\\Scripts\\python.exe spikes\\transfer_probe.py --phone "Internal storage/DCIM/Camera/x.mp4"
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import mmap
import os
import struct
import sys
import threading
import time
import traceback
import uuid
import winreg
from ctypes import HRESULT, POINTER, byref, c_int, c_long, c_uint, c_void_p, c_wchar_p
from ctypes.wintypes import BOOL, DWORD, HANDLE, HWND, LPARAM
from dataclasses import dataclass
from pathlib import Path

import comtypes
import comtypes.client as cc
from comtypes import COMMETHOD, GUID, COMObject, IUnknown

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# --------------------------------------------------------------------------
# Constants (shellapi.h / shobjidl_core.h / WinBase.h)
# --------------------------------------------------------------------------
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
CLSID_FileOperation = GUID("{3AD05575-8857-4850-9277-11B85BDB8E09}")
RECYCLE_BIN = "::{645FF040-5081-101B-9F08-00AA002F954E}"  # the bin as a shell folder
CSIDL_BITBUCKET = 10

DRIVE_FIXED = 3
MAX_PATH = 260
EXPLORER = r"Software\Microsoft\Windows\CurrentVersion\Explorer"
POLICIES = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"

GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x1
OPEN_EXISTING = 3
FILE_FLAG_NO_BUFFERING = 0x20000000
FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
INVALID_HANDLE = c_void_p(-1).value

MIB = 1024 * 1024
CHUNK = 4 * MIB                  # multiple of every sector size
BIG = 1024 * MIB + 1234          # not a multiple of 4096 on purpose
FOLDER = "SizeSeekerWeb-Testlauf"

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateFileW.argtypes = [c_wchar_p, DWORD, DWORD, c_void_p, DWORD, DWORD, HANDLE]
kernel32.CreateFileW.restype = HANDLE
kernel32.ReadFile.argtypes = [HANDLE, c_void_p, DWORD, POINTER(DWORD), c_void_p]
kernel32.CloseHandle.argtypes = [HANDLE]
user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.GetWindowThreadProcessId.argtypes = [HWND, POINTER(DWORD)]
user32.IsWindowVisible.argtypes = [HWND]
shell32 = ctypes.OleDLL("shell32")  # raises OSError for failed HRESULTs
ole32 = ctypes.WinDLL("ole32")
ole32.CoTaskMemFree.argtypes = [c_void_p]
ole32.CoTaskMemFree.restype = None


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------
results: dict[str, dict[str, str]] = {}  # label -> drive -> value
failed: list[str] = []


def section(title: str) -> None:
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


def note(drive: str, label: str, value) -> None:
    """A measured value: shown now and in the table at the end."""
    results.setdefault(label, {})[drive] = str(value)
    print(f"  {label:<46} {value}")


def check(drive: str, label: str, ok: bool, detail: str = "") -> bool:
    note(drive, label, ("ja" if ok else "NEIN") + (f" ({detail})" if detail else ""))
    if not ok:
        failed.append(f"{drive} {label}")
    return ok


def code(exc: BaseException) -> str:
    number = getattr(exc, "hresult", None) or getattr(exc, "winerror", None)
    return f"0x{number & 0xFFFFFFFF:08X}" if number else f"{type(exc).__name__}: {exc}"


def rate(size: int, seconds: float) -> str:
    return f"{seconds:.2f} s = {size / MIB / seconds:.0f} MiB/s"


# --------------------------------------------------------------------------
# Shell interfaces. There is no type library for them: the vtable is written
# out here, so number and order of the methods must match shobjidl_core.h.
# --------------------------------------------------------------------------
def method(name: str, *types):
    return COMMETHOD([], HRESULT, name, *[(["in"], t) for t in types])


class IShellItem(IUnknown):
    _iid_ = GUID("{43826D1E-E718-42EE-BC55-A1E261C37BFE}")
    _methods_ = [
        method("BindToHandler", c_void_p, POINTER(GUID), POINTER(GUID), POINTER(c_void_p)),
        method("GetParent", POINTER(c_void_p)),
        method("GetDisplayName", DWORD, POINTER(c_void_p)),
        method("GetAttributes", DWORD, POINTER(DWORD)),
        method("Compare", c_void_p, DWORD, POINTER(c_int)),
    ]


ITEM = POINTER(IShellItem)


class IFileOperationProgressSink(IUnknown):
    _iid_ = GUID("{04B0F1A7-9490-44BC-96E1-4296A31252E2}")
    # the result of an operation is passed as c_long, so that it arrives as a plain number
    _methods_ = [
        method("StartOperations"),
        method("FinishOperations", c_long),
        method("PreRenameItem", DWORD, ITEM, c_wchar_p),
        method("PostRenameItem", DWORD, ITEM, c_wchar_p, c_long, ITEM),
        method("PreMoveItem", DWORD, ITEM, ITEM, c_wchar_p),
        method("PostMoveItem", DWORD, ITEM, ITEM, c_wchar_p, c_long, ITEM),
        method("PreCopyItem", DWORD, ITEM, ITEM, c_wchar_p),
        method("PostCopyItem", DWORD, ITEM, ITEM, c_wchar_p, c_long, ITEM),
        method("PreDeleteItem", DWORD, ITEM),
        method("PostDeleteItem", DWORD, ITEM, c_long, ITEM),
        method("PreNewItem", DWORD, ITEM, c_wchar_p),
        method("PostNewItem", DWORD, ITEM, c_wchar_p, c_wchar_p, DWORD, c_long, ITEM),
        method("UpdateProgress", c_uint, c_uint),
        method("ResetTimer"),
        method("PauseTimer"),
        method("ResumeTimer"),
    ]


SINK = POINTER(IFileOperationProgressSink)


class IFileOperation(IUnknown):
    _iid_ = GUID("{947AAB5F-0A5C-4C13-B4D6-4BF7836FC9F8}")
    _methods_ = [
        method("Advise", SINK, POINTER(DWORD)),
        method("Unadvise", DWORD),
        method("SetOperationFlags", DWORD),
        method("SetProgressMessage", c_wchar_p),
        method("SetProgressDialog", c_void_p),
        method("SetProperties", c_void_p),
        method("SetOwnerWindow", HWND),
        method("ApplyPropertiesToItem", ITEM),
        method("ApplyPropertiesToItems", c_void_p),
        method("RenameItem", ITEM, c_wchar_p, SINK),
        method("RenameItems", c_void_p, c_wchar_p),
        method("MoveItem", ITEM, ITEM, c_wchar_p, SINK),
        method("MoveItems", c_void_p, ITEM),
        method("CopyItem", ITEM, ITEM, c_wchar_p, SINK),
        method("CopyItems", c_void_p, ITEM),
        method("DeleteItem", ITEM, SINK),
        method("DeleteItems", c_void_p),
        method("NewItem", ITEM, DWORD, c_wchar_p, c_wchar_p, SINK),
        method("PerformOperations"),
        COMMETHOD([], HRESULT, "GetAnyOperationsAborted", (["out"], POINTER(BOOL))),
    ]


def shell_item(name: str):
    item = ITEM()
    shell32.SHCreateItemFromParsingName(c_wchar_p(name), None, byref(IShellItem._iid_), byref(item))
    return item


def item_path(item) -> str | None:
    if not item:
        return None
    text = c_void_p()
    item.GetDisplayName(SIGDN_FILESYSPATH, byref(text))
    try:
        return ctypes.wstring_at(text)
    finally:
        ole32.CoTaskMemFree(text)


class RecycleGuard(COMObject):
    """Lets exactly one expected item pass, and only if Windows is going to recycle it.

    Every method takes ``this``: without it comtypes ignores the returned number
    and answers S_OK, which would let every deletion pass. An exception in a
    method becomes a failure, so it stops the deletion as well. All methods are
    there, because comtypes answers E_NOTIMPL for missing ones.
    """
    _com_interfaces_ = [IFileOperationProgressSink]

    def __init__(self, path: str, mode: str = "guard") -> None:
        super().__init__()
        self.path, self.mode = path, mode
        self.flags: int | None = None    # dwFlags of PreDeleteItem
        self.result: int | None = None   # hrDelete of PostDeleteItem
        self.recycled: str | None = None  # path in the bin, None: not recycled

    def PreDeleteItem(self, this, flags, item):
        self.flags = flags
        if self.mode == "broken":
            raise RuntimeError("raised on purpose")
        if self.mode == "look":  # only asks what Windows is going to do
            return E_ABORT
        if self.mode == "open":  # only for the counter-test with an own file
            return S_OK
        if not flags & TSF_DELETE_RECYCLE_IF_POSSIBLE or item_path(item).lower() != self.path.lower():
            return E_ABORT
        return S_OK

    def PostDeleteItem(self, this, flags, item, result, created):
        self.result = result
        self.recycled = item_path(created)
        return S_OK

    def _pass(self, this, *args):
        return S_OK

    def _refuse(self, this, *args):
        return E_ABORT

    StartOperations = FinishOperations = UpdateProgress = ResetTimer = PauseTimer = ResumeTimer = _pass
    PostRenameItem = PostMoveItem = PostCopyItem = PostNewItem = _pass
    PreRenameItem = PreMoveItem = PreCopyItem = PreNewItem = _refuse


@dataclass
class Outcome:
    flags: int | None
    error: str | None         # of PerformOperations
    result: int | None
    recycled: str | None
    aborted: bool | None      # GetAnyOperationsAborted
    milliseconds: float
    windows: int              # visible windows of this process meanwhile

    def __str__(self) -> str:
        flags = "-" if self.flags is None else f"0x{self.flags:X}"
        result = "-" if self.result is None else f"0x{self.result & 0xFFFFFFFF:08X}"
        return f"dwFlags {flags}, Aufruf {self.error or 'S_OK'}, Datei {result}, {self.milliseconds:.0f} ms"


class WindowWatch:
    """Counts visible windows of this process while it is active (a dialog would be one)."""

    def __enter__(self):
        self.seen: set[int] = set()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join()

    def _run(self) -> None:
        def look(window, _):
            pid = DWORD()
            user32.GetWindowThreadProcessId(window, byref(pid))
            if pid.value == os.getpid() and user32.IsWindowVisible(window):
                self.seen.add(window)
            return True

        callback = ctypes.WINFUNCTYPE(BOOL, HWND, LPARAM)(look)
        while True:
            user32.EnumWindows(callback, 0)
            if self._stop.wait(0.01):
                return


def in_shell_thread(work):
    """Runs ``work`` in a thread of its own with its own apartment, as the app would.

    comtypes initialises COM only in the thread that imports it.
    """
    answer: list = []

    def run() -> None:
        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
        try:
            answer.append((work(), None))
        except BaseException as exc:  # noqa: BLE001 - handed to the caller
            # without its traceback, which would keep COM objects alive beyond this thread
            answer.append((None, exc.with_traceback(None)))
        # no CoUninitialize: no COM object may outlive its apartment (see sizeseekerweb/wpd.py)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(60)
    if not answer:
        raise TimeoutError("Windows did not answer within 60 s (a dialog?)")
    value, exc = answer[0]
    if exc is not None:
        raise exc
    return value


def shell_delete(path: str, flags: int, mode: str = "guard") -> Outcome:
    """One file, one operation, one sink."""
    def work() -> Outcome:
        guard = RecycleGuard(path, mode)  # referenced until the operation is over
        operation = cc.CreateObject(CLSID_FileOperation, clsctx=comtypes.CLSCTX_INPROC_SERVER,
                                    interface=IFileOperation)
        operation.SetOperationFlags(flags)
        error = aborted = None
        start = time.perf_counter()
        with WindowWatch() as watch:
            try:
                operation.DeleteItem(shell_item(path), guard)
                operation.PerformOperations()
            except (comtypes.COMError, OSError) as exc:
                error = code(exc)
        elapsed = (time.perf_counter() - start) * 1000
        try:
            aborted = bool(operation.GetAnyOperationsAborted())
        except comtypes.COMError:
            pass
        return Outcome(guard.flags, error, guard.result, guard.recycled, aborted, elapsed, len(watch.seen))

    return in_shell_thread(work)


def shell_restore(recycled: str, original: str) -> None:
    """Moves an own file out of the bin to where it was. Never replaces a file."""
    if os.path.lexists(original):
        raise FileExistsError(original)

    class Pass(RecycleGuard):
        PreMoveItem = RecycleGuard._pass
        PreDeleteItem = RecycleGuard._refuse

    def work() -> None:
        operation = cc.CreateObject(CLSID_FileOperation, clsctx=comtypes.CLSCTX_INPROC_SERVER,
                                    interface=IFileOperation)
        operation.SetOperationFlags(NO_UI)
        sink = Pass(original)
        folder, name = os.path.split(original)
        operation.MoveItem(shell_item(f"{RECYCLE_BIN}\\{recycled}"), shell_item(folder), name, sink)
        operation.PerformOperations()

    in_shell_thread(work)


def shown_in_bin(below: str) -> list[tuple[str, str]]:
    """(original folder, path in the bin) of the entries the bin shows for files from ``below``."""
    def work():
        entries = cc.CreateObject("Shell.Application", dynamic=True).NameSpace(CSIDL_BITBUCKET).Items()
        found = []
        for i in range(entries.Count):
            entry = entries.Item(i)
            origin = entry.ExtendedProperty("System.Recycle.DeletedFrom") or ""
            if (origin + "\\").lower().startswith(below.lower() + "\\"):
                found.append((origin, entry.Path))
        return found

    return in_shell_thread(work)


def bin_files(folder: str) -> list[tuple[str, str, int, bool]]:
    """(info file, original path, size, data still there) for every $I file of one bin folder."""
    found = []
    with os.scandir(folder) as entries:
        for entry in entries:
            if not entry.name.upper().startswith("$I"):
                continue
            with open(entry.path, "rb") as file:
                data = file.read()
            if len(data) < 28:
                continue
            version, size = struct.unpack_from("<qq", data)
            text = data[28:] if version == 2 else data[24:]
            original = text.decode("utf-16-le", "replace").split("\0")[0]
            found.append((entry.path, original, size, os.path.lexists(os.path.join(folder, "$R" + entry.name[2:]))))
    return found


# --------------------------------------------------------------------------
# What can be known beforehand (only reads)
# --------------------------------------------------------------------------
class SHQUERYRBINFO(ctypes.Structure):
    _fields_ = [("cbSize", DWORD), ("i64Size", ctypes.c_longlong), ("i64NumItems", ctypes.c_longlong)]


@dataclass
class BinState:
    drive_type: int
    volume: str | None         # {GUID}
    nuke: int | None           # NukeOnDelete of the volume
    capacity: int | None       # MaxCapacity in bytes
    used: int | None
    entries: int | None
    policy: str | None         # a group policy that concerns the bin

    def refusal(self, path: str, size: int) -> str | None:
        """Why this file must not be deleted, None if it may be tried. Unknown means no."""
        if self.drive_type != DRIVE_FIXED:
            return "kein fest eingebundenes Laufwerk"
        if self.policy:
            return f"Gruppenrichtlinie {self.policy}"
        if self.volume is None or self.nuke is None or not self.capacity:
            return "Papierkorb-Einstellungen unbekannt"
        if self.nuke != 0:
            return "Papierkorb ist für das Laufwerk abgeschaltet"
        if self.used is None:
            return "Belegung des Papierkorbs unbekannt"
        if len(path) >= MAX_PATH:
            return "Pfad zu lang für den Papierkorb"
        limit = self.capacity - max(64 * MIB, self.capacity // 100)  # reserve: how Windows rounds is not known
        if size > limit:
            return "Datei größer als der Papierkorb"
        if self.used + size > limit:
            return "Papierkorb zu voll, ältere Einträge würden verdrängt"
        return None


def registry_value(root: int, key: str, name: str):
    try:
        with winreg.OpenKey(root, key) as opened:
            return winreg.QueryValueEx(opened, name)[0]
    except FileNotFoundError:
        return None


def bin_state(path: str) -> BinState:
    # the volume the file is on, which a drive letter alone does not tell (folders can be mount points)
    mount = ctypes.create_unicode_buffer(1024)
    if not kernel32.GetVolumePathNameW(c_wchar_p(path), mount, len(mount)):
        raise ctypes.WinError(ctypes.get_last_error())
    name = ctypes.create_unicode_buffer(64)
    volume = None
    if kernel32.GetVolumeNameForVolumeMountPointW(mount, name, len(name)):  # fails for subst and network
        volume = name.value[name.value.index("{"):name.value.index("}") + 1]
    key = rf"{EXPLORER}\BitBucket\Volume\{volume}"
    nuke = registry_value(winreg.HKEY_CURRENT_USER, key, "NukeOnDelete") if volume else None
    capacity = registry_value(winreg.HKEY_CURRENT_USER, key, "MaxCapacity") if volume else None
    policy = None
    for root, hive in ((winreg.HKEY_CURRENT_USER, "HKCU"), (winreg.HKEY_LOCAL_MACHINE, "HKLM")):
        if registry_value(root, POLICIES, "NoRecycleFiles"):
            policy = f"NoRecycleFiles ({hive})"
        elif registry_value(root, POLICIES, "RecycleBinSize") is not None:
            policy = policy or f"RecycleBinSize ({hive})"
    info = SHQUERYRBINFO(ctypes.sizeof(SHQUERYRBINFO))
    try:
        shell32.SHQueryRecycleBinW(mount, byref(info))
        used, entries = info.i64Size, info.i64NumItems
    except OSError:
        used = entries = None
    return BinState(kernel32.GetDriveTypeW(mount), volume, nuke,
                    capacity * MIB if capacity is not None else None, used, entries, policy)


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------
class Workspace:
    """The test folder of one drive and every file made in it. Nothing else is ever removed."""

    def __init__(self, drive: str) -> None:
        self.drive = drive
        self.root = f"{drive}\\{FOLDER}"
        self.files: list[str] = []
        self.folders: list[str] = []
        self.recycled: dict[str, str] = {}  # original -> path in the bin, until restored
        self.bin_folder: str | None = None

    def create(self) -> None:
        os.mkdir(self.root)  # fails if it is there already: then it is not ours
        self.folders.append(self.root)

    def folder(self, *parts: str) -> str:
        path = self.root
        for part in parts:
            path = os.path.join(path, part)
            if path not in self.folders:
                os.mkdir(path)
                self.folders.append(path)
        return path

    def own(self, path: str) -> str:
        self.files.append(path)
        return path

    def write(self, path: str, data: bytes) -> str:
        with open(path, "xb") as file:
            self.own(path)
            file.write(data)
        return path

    def clean(self) -> list[str]:
        """What could not be put back or removed."""
        rest = []
        for original, recycled in list(self.recycled.items()):
            try:
                shell_restore(recycled, original)
                del self.recycled[original]
            except Exception as exc:  # noqa: BLE001 - everything else still has to be cleaned up
                rest.append(f"im Papierkorb geblieben: {original} (dort {recycled}): {code(exc)}")
        for path in dict.fromkeys(self.files):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                rest.append(f"nicht entfernt: {path}: {exc}")
        for path in reversed(self.folders):
            try:
                os.rmdir(path)  # only empty ones
            except OSError as exc:
                rest.append(f"Ordner nicht entfernt: {path}: {exc}")
        return rest


def read_unbuffered(path: str):
    """Blocks of a file straight from the disk, past the file cache of Windows.

    Position, length and buffer must be multiples of the sector size: the buffer
    is from mmap (starts at a memory page) and every read asks for a whole CHUNK.
    Only the last one returns less. After it the position is odd, so nothing may
    be read any more. A block is valid until the next one is asked for.
    """
    handle = kernel32.CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, None, OPEN_EXISTING,
                                  FILE_FLAG_NO_BUFFERING | FILE_FLAG_SEQUENTIAL_SCAN, None)
    if handle == INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        buffer = mmap.mmap(-1, CHUNK)
        address = ctypes.addressof(ctypes.c_char.from_buffer(buffer))
        view = memoryview(buffer)
        got = DWORD(CHUNK)
        while got.value == CHUNK:
            if not kernel32.ReadFile(handle, address, CHUNK, byref(got), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if got.value:
                yield view[:got.value]
    finally:
        kernel32.CloseHandle(handle)


def read_buffered(path: str):
    with open(path, "rb", buffering=0) as file:
        while block := file.read(CHUNK):
            yield block


def sha256(blocks) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    for block in blocks:
        digest.update(block)
        size += len(block)
    return digest.hexdigest(), size


def copy_blocks(blocks, space: Workspace, folder: str, name: str, modified: float | None) -> tuple[str, int, str]:
    """(H1, bytes, path): part file, fsync, date, rename without replacing."""
    part = space.own(os.path.join(folder, f".ssw-{uuid.uuid4().hex}-1.part"))
    target = os.path.join(folder, name)
    digest, size = hashlib.sha256(), 0
    with open(part, "xb", buffering=0) as file:
        for block in blocks:
            digest.update(block)
            size += len(block)
            view = memoryview(block)
            while view:
                view = view[file.write(view):]
        os.fsync(file.fileno())
    if modified is not None:
        os.utime(part, (modified, modified))
    os.rename(part, target)
    space.own(target)
    return digest.hexdigest(), size, target


# --------------------------------------------------------------------------
# Steps
# --------------------------------------------------------------------------
def step_before(space: Workspace) -> BinState:
    drive = space.drive
    section(f"{drive} 1. Vorabprüfung (nur lesend)")
    state = bin_state(space.root)
    note(drive, "Laufwerkstyp", "fest (3)" if state.drive_type == DRIVE_FIXED else state.drive_type)
    note(drive, "NukeOnDelete", state.nuke)
    note(drive, "Papierkorb Kapazität", "?" if state.capacity is None else f"{state.capacity / MIB:.0f} MiB")
    note(drive, "Papierkorb belegt", "?" if state.used is None else
         f"{state.used / MIB:.0f} MiB, {state.entries} Einträge")
    note(drive, "Gruppenrichtlinie", state.policy or "keine")
    path = f"{space.root}\\x.bin"
    small = state.refusal(path, 5000)
    note(drive, "Entscheidung kleine Datei", small or "darf in den Papierkorb")
    if state.capacity and state.used is not None:
        note(drive, "Entscheidung gedacht: größer als Papierkorb", state.refusal(path, state.capacity + 1))
        note(drive, "Entscheidung gedacht: Belegung + Datei zu viel",
             state.refusal(path, state.capacity - state.used) or "darf")
    return state


def step_refused(space: Workspace) -> None:
    drive = space.drive
    section(f"{drive} 2. Nicht löschen, wenn Windows nicht recycelt (eigene Testdateien)")
    data = os.urandom(4321)
    path = space.write(f"{space.root}\\ssw Wächter für Ärger.bin", data)

    def kept(label: str, outcome: Outcome, file: str = path) -> None:
        with open(file, "rb") as opened:
            same = opened.read() == data
        check(drive, label, same and outcome.recycled is None and outcome.error is not None
              and not outcome.windows, str(outcome))

    kept("ohne Recycle-Flags: abgebrochen, Datei da", shell_delete(path, NO_UI))
    kept("Fehler im Sink: abgebrochen, Datei da", shell_delete(path, RECYCLE, "broken"))
    with open(path, "rb"):  # Python opens without FILE_SHARE_DELETE
        kept("Datei in Benutzung: Fehler, Datei da", shell_delete(path, RECYCLE))

    # a case in which Windows itself decides against the bin: the path is too long for it
    for length, recycles in ((MAX_PATH - 1, True), (MAX_PATH, False)):
        name = "lang " + "x" * 40 + ".bin"
        middle = length - len(space.root) - len(name) - 2
        folder = space.folder("o" * (middle // 2), "ö" * (middle - middle // 2 - 1))
        long = space.write(os.path.join(folder, name), data)
        assert len(long) == length
        seen = shell_delete(long, RECYCLE, "look")
        says = seen.flags is not None and bool(seen.flags & TSF_DELETE_RECYCLE_IF_POSSIBLE)
        check(drive, f"Pfad {length} Zeichen: Windows würde {'' if recycles else 'nicht '}recyceln",
              says == recycles and os.path.lexists(long), str(seen))
    kept(f"Pfad {MAX_PATH} Zeichen: Wächter bricht ab, Datei da", shell_delete(long, RECYCLE), long)
    outcome = shell_delete(long, RECYCLE, "open")
    if outcome.recycled:
        space.recycled[long] = outcome.recycled
    destroyed = not os.path.lexists(long) and outcome.recycled is None and not shown_in_bin(space.root)
    note(drive, "  dieselbe Datei ohne Wächter", f"{'ENDGÜLTIG gelöscht' if destroyed else 'nicht endgültig gelöscht'}, "
         f"{outcome.windows} Dialoge ({outcome})")


def step_recycle(space: Workspace) -> None:
    drive = space.drive
    section(f"{drive} 3. In den Papierkorb und zurück (eigene Testdatei)")
    path = space.write(f"{space.root}\\ssw Süße Grüße {uuid.uuid4().hex[:8]}.bin", os.urandom(54321))
    modified = os.stat(path).st_mtime_ns
    before = sha256(read_unbuffered(path))
    state = bin_state(path)
    refusal = state.refusal(path, before[1])
    if refusal:
        check(drive, "in den Papierkorb gelegt", False, f"nicht versucht: {refusal}")
        return
    outcome = shell_delete(path, RECYCLE)
    if outcome.recycled:
        space.recycled[path] = outcome.recycled
        space.bin_folder = os.path.dirname(outcome.recycled)
    check(drive, "in den Papierkorb gelegt", outcome.error is None and outcome.recycled is not None, str(outcome))
    check(drive, "kein Dialog", outcome.windows == 0)
    check(drive, "Original weg", not os.path.lexists(path))
    if not outcome.recycled:
        return
    check(drive, "geliefertes Element: Prüfsumme gleich", sha256(read_unbuffered(outcome.recycled)) == before)
    shown = shown_in_bin(space.root)
    check(drive, "in der Auflistung des Papierkorbs", [p.lower() for _, p in shown] == [outcome.recycled.lower()])
    after = bin_state(space.root)
    check(drive, "Einträge / Belegung gewachsen um", (after.entries - state.entries, after.used - state.used)
          == (1, before[1]), f"{after.entries - state.entries} / {after.used - state.used} Bytes")
    listed = [size for _, _, size, there in bin_files(space.bin_folder) if there]
    note(drive, "Belegung laut $I-Dateien (Gegenprobe)",
         f"{sum(listed) / MIB:.0f} MiB, {len(listed)} Einträge, "
         f"{'gleich' if (sum(listed), len(listed)) == (after.used, after.entries) else 'ANDERS'}")
    shell_restore(outcome.recycled, path)
    if os.path.lexists(path) and not os.path.lexists(outcome.recycled):
        del space.recycled[path]
    check(drive, "wiederhergestellt, Prüfsumme und Datum gleich",
          os.path.lexists(path) and sha256(read_unbuffered(path)) == before and os.stat(path).st_mtime_ns == modified)


def step_rename(space: Workspace) -> None:
    drive = space.drive
    section(f"{drive} 4. os.rename auf einen bestehenden Namen")
    one = space.write(f"{space.root}\\eins ä.bin", b"one" * 100)
    two = space.write(f"{space.root}\\zwei ö.bin", b"two" * 100)
    try:
        os.rename(one, two)
        answer = None
    except FileExistsError as exc:
        answer = f"WinError {exc.winerror}"
    intact = os.path.exists(one) and Path(one).read_bytes() == b"one" * 100 and Path(two).read_bytes() == b"two" * 100
    check(drive, "os.rename scheitert, beide unverändert", answer is not None and intact, answer or "kein Fehler")


def step_unbuffered(space: Workspace) -> str:
    drive = space.drive
    section(f"{drive} 5. Zurücklesen an der Platte vorbei am Cache (FILE_FLAG_NO_BUFFERING)")
    sizes = (0, 1, 4095, 4096, 4097, CHUNK - 1, CHUNK, CHUNK + 1, 3 * CHUNK + 12345)
    wrong = []
    for size in sizes:
        data = os.urandom(size)
        path = space.write(f"{space.root}\\größe {size}.bin", data)
        if sha256(read_unbuffered(path)) != (hashlib.sha256(data).hexdigest(), size):
            wrong.append(size)
    check(drive, f"Prüfsumme bei {len(sizes)} Größen (0 bis {sizes[-1]} Bytes)", not wrong, f"falsch: {wrong}" if wrong else "")

    block = bytearray(os.urandom(64 * MIB))
    digest = hashlib.sha256()

    def blocks():
        left, number = BIG, 0
        while left:
            block[:8] = struct.pack("<q", number)
            yield memoryview(block)[:min(left, len(block))]
            left -= min(left, len(block))
            number += 1

    start = time.perf_counter()
    for part in blocks():
        digest.update(part)
    note(drive, "nur SHA-256, aus dem Speicher", rate(BIG, time.perf_counter() - start))
    path = f"{space.root}\\großes Video.bin"
    start = time.perf_counter()
    with open(path, "xb", buffering=0) as file:
        space.own(path)
        for part in blocks():
            while part:
                part = part[file.write(part):]
        os.fsync(file.fileno())
    note(drive, f"Schreiben + fsync ({BIG} Bytes)", rate(BIG, time.perf_counter() - start))
    for label, reader in (("gepuffert", read_buffered), ("ungepuffert", read_unbuffered)):
        start = time.perf_counter()
        answer = sha256(reader(path))
        elapsed = time.perf_counter() - start
        check(drive, f"Zurücklesen + SHA-256 {label}", answer == (digest.hexdigest(), BIG), rate(BIG, elapsed))
    return path


def step_copy(source: str, space: Workspace, target: Workspace) -> None:
    drive = space.drive
    section(f"{drive} 6. Kopie {drive} -> {target.drive} mit H1/H2")
    stamp = os.stat(source)
    start = time.perf_counter()
    h1, size, copy = copy_blocks(read_unbuffered(source), target, target.folder(f"Ziel für {drive[0]}"),
                                 "Kopie für später.bin", stamp.st_mtime)
    copied = time.perf_counter()
    h2 = sha256(read_unbuffered(copy))
    done = time.perf_counter()
    note(drive, "Kopie nach", target.drive)
    check(drive, "Kopieren mit H1, fsync, Umbenennen", size == stamp.st_size, rate(size, copied - start))
    check(drive, "H2 (ungepuffert) = H1", h2 == (h1, size), rate(size, done - copied))
    check(drive, "Änderungsdatum übernommen", abs(os.stat(copy).st_mtime - stamp.st_mtime) < 0.001)


def look_up(dev, path: str):
    """The object at ``path`` as the phone lists it now; only its size and date are used."""
    from sizeseekerweb import wpd
    from sizeseekerweb.media_sources import index_name

    parents = [wpd.ROOT]
    *folders, name = path.split("/")
    for part in folders:
        parents = [child.id for parent in parents for child in dev.children(parent)
                   if child.is_folder and index_name(child.name) == part]
    found = [child for parent in parents for child in dev.children(parent)
             if not child.is_folder and index_name(child.name) == name]
    if len(found) != 1:
        raise LookupError(f"{len(found)} Dateien unter diesem Pfad")
    if found[0].size is None:
        raise LookupError("das Handy nennt keine Größe")
    return found[0]


def step_phone(paths: list[str], space: Workspace) -> None:
    from sizeseekerweb import wpd
    from sizeseekerweb.media_sources import PhoneFiles, mtp_sources

    section("Handy (nur lesend, am echten Gerät noch ungetestet)")
    phones = mtp_sources()
    if len(phones) != 1:
        print(f"  {len(phones)} Handys gefunden, gebraucht wird genau eines: anschließen, entsperren,")
        print("  Dateiübertragung am Handy erlauben. Der Handy-Teil wurde nicht ausgeführt.")
        failed.append("Handy: nicht genau ein Gerät")
        return
    phone = phones[0]
    print(f"  Gerät: {phone.name}")
    for number, path in enumerate(paths, 1):
        path = path.replace("\\", "/").strip("/")
        label = f"Handy {number}"
        print(f"\n  {label}: {path}")
        try:
            with wpd.LOCK, phone.open() as dev:
                listed = look_up(dev, path)
                info = PhoneFiles().find(dev, path, listed.size, listed.modified)
                start = time.perf_counter()
                extension = os.path.splitext(info.name)[1]
                h1, size, copy = copy_blocks(dev.read(info.id), space, space.folder("handy"),
                                             f"Kopie {number}{extension}", info.modified)
                copied = time.perf_counter()
            check(label, "Kopieren mit H1", size == listed.size, f"{size} Bytes, {rate(size, copied - start)}")
            start = time.perf_counter()
            h2 = sha256(read_unbuffered(copy))
            check(label, "H2 (Kopie, ungepuffert) = H1", h2 == (h1, size), rate(size, time.perf_counter() - start))
            with wpd.LOCK, phone.open() as dev:  # a new session and a new search
                start = time.perf_counter()
                info = PhoneFiles().find(dev, path, listed.size, listed.modified)
                found = time.perf_counter()
                h3 = sha256(dev.read(info.id))
            done = time.perf_counter()
            check(label, "H3 (Original erneut gelesen) = H1", h3 == (h1, size),
                  f"{rate(size, done - found)}, Suchen {found - start:.2f} s")
        except Exception as exc:  # noqa: BLE001 - COM errors, unplugged, not found
            check(label, "ohne Fehler", False, f"{code(exc)} {exc}")


# --------------------------------------------------------------------------
def table() -> None:
    columns = list(dict.fromkeys(column for values in results.values() for column in values))
    for column in columns:
        section(f"Ergebnis {column}")
        for label, values in results.items():
            if column in values:
                print(f"  {label:<48} {values[column]}")


def clean_up(spaces: list[Workspace]) -> None:
    section("Aufräumen")
    for space in spaces:
        if not space.folders:
            continue
        rest = space.clean()
        try:
            rest += [f"im Papierkorb: {p} (aus {o})" for o, p in shown_in_bin(space.root)]
        except Exception as exc:  # noqa: BLE001
            rest.append(f"Papierkorb nicht auflistbar: {code(exc)}")
        for line in rest:
            print(f"  !!! REST {line}")
            failed.append(f"{space.drive} Rest")
        print(f"  {space.root}: {'noch da' if os.path.lexists(space.root) else 'entfernt'}; "
              f"{'REST, siehe oben' if rest else 'keine eigene Datei mehr im Papierkorb'}")
        if space.bin_folder:
            for info, original, _size, there in bin_files(space.bin_folder):
                if original.lower().startswith(space.root.lower() + "\\") and not there:
                    print(f"  Info-Datei ohne Inhalt, von Windows zurückgelassen: {info}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Recycle bin, copy and checksum probe")
    parser.add_argument("--drives", nargs="+", default=["C", "J"], choices=["C", "J"])
    parser.add_argument("--phone", action="append", metavar="PATH",
                        help="file on the phone, e.g. 'Internal storage/DCIM/Camera/x.mp4'; only copies from the phone")
    args = parser.parse_args()
    spaces = [Workspace(f"{letter}:") for letter in (["C"] if args.phone else dict.fromkeys(args.drives))]
    for space in spaces:
        if os.path.lexists(space.root):
            print(f"{space.root} gibt es schon. Das Skript benutzt nur Ordner, die es selbst anlegt. Abbruch.")
            return 2
        if not os.path.isdir(space.drive + "\\"):
            print(f"Laufwerk {space.drive} ist nicht angeschlossen. Abbruch.")
            return 2
    try:
        for space in spaces:
            space.create()
        if args.phone:
            step_phone(args.phone, spaces[0])
        else:
            for number, space in enumerate(spaces):
                step_before(space)
                step_refused(space)
                step_recycle(space)
                step_rename(space)
                source = step_unbuffered(space)
                step_copy(source, space, spaces[(number + 1) % len(spaces)])
    except Exception as exc:  # noqa: BLE001
        failed.append(f"Abbruch: {code(exc)}")
        traceback.print_exc()
    finally:
        clean_up(spaces)
    table()
    section("Ende")
    for line in failed:
        print(f"  NICHT BESTANDEN: {line}")
    if not failed:
        print("  alle Prüfungen bestanden")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
