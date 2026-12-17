"""Show a file of a phone in Windows Explorer: its folder opened, the file selected.

Explorer has no file system path for a phone. Its folders are found in the shell namespace
instead, the way a user clicks there: from "This PC" to the phone, then storage and folder by
folder by the names Explorer shows. The phone is the item whose parsing name ends with the WPD
device id the server got from Windows (``MtpSource.device_id``); only if there is none, its name
counts, and only if exactly one item has it. The browser names nothing but an indexed file.

Then ``SHOpenFolderAndSelectItems`` opens the folder and selects the file. Nothing is ever opened
or executed and nothing is written: the shell items are only listed and asked for their names.
If the file is not in the folder Explorer shows (e.g. a name with "/" that the index keeps as
"_"), the folder alone is opened: ``explorer "<parsing name>"``, as :func:`system.reveal_in_explorer`
does for folders. ``SHOpenFolderAndSelectItems`` without items would open the folder above it
instead, and selecting some other file of the folder would point at the wrong one. That parsing
name comes from the shell item, never from the browser, and is only used for a folder of a device
under "This PC" (not a ZIP file or anything else Explorer would run or open with a program).

All of it happens in a thread of its own with COM initialised there (STA), one at a time, and
the caller waits at most :data:`TIMEOUT`: a phone that does not answer never blocks the server.
"""

from __future__ import annotations

import ctypes
import logging
import subprocess
import sys
import threading
import traceback
from dataclasses import dataclass, field

from . import foreground
from .media_index import clean_path
from .media_sources import index_name

log = logging.getLogger(__name__)

THIS_PC = "::{20D04FE0-3AEA-1069-A2D8-08002B30309D}"
TIMEOUT = 60.0  # seconds: Explorer lists big folders of a phone slowly
REASONS = {  # RevealError.reason -> (HTTP status, message)
    "unsupported": (501, "Showing files of a phone in Explorer is not possible on this system"),
    "not_a_phone": (400, "Only for files on a phone"),
    "phone_not_found": (404, "Explorer does not show this phone"),
    "phone_ambiguous": (409, "Explorer shows several phones with this name"),
    "folder_not_found": (404, "Explorer does not show the folder of this file"),
    "folder_ambiguous": (409, "Explorer shows several folders with this name"),
    "busy": (409, "Explorer is already being opened"),
    "timeout": (504, "The phone did not answer in time"),
    "failed": (500, "Explorer could not be opened"),
}


class RevealError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Node:
    """An item of the shell namespace."""
    names: tuple[str, ...]   # what Explorer shows (first), the name for renaming, the file name
    parsing: str             # desktop-absolute parsing name
    folder: bool = False     # SFGAO_FOLDER
    stream: bool = False     # SFGAO_STREAM: a ZIP file, for example, is a folder and a stream
    handle: object = field(default=None, repr=False, compare=False)


def available() -> bool:
    """Can this system do it at all? Asks no device and starts nothing."""
    if sys.platform != "win32":
        return False
    try:
        import comtypes  # noqa: F401

        return hasattr(ctypes.windll.shell32, "SHOpenFolderAndSelectItems")
    except Exception:  # noqa: BLE001 - no comtypes: no shell namespace
        return False


# ---------------------------------------------------------------- finding the file
def _is(node: Node, name: str) -> bool:
    return any(index_name(n) == name for n in node.names if n)


def find_device(nodes: list[Node], device_id: str | None, name: str | None) -> Node:
    """The phone among the items of "This PC": by its device id, otherwise by a name only it has."""
    if device_id:
        wanted = device_id.lower()
        found = [n for n in nodes if n.folder and n.parsing.lower().endswith(wanted)]
        if len(found) == 1:
            return found[0]
    found = [n for n in nodes if n.folder and name and name in n.names] if name else []
    if len(found) > 1:
        raise RevealError("phone_ambiguous")
    if not found:
        raise RevealError("phone_not_found")
    return found[0]


def folder_argument(node: Node) -> str:
    """What ``explorer`` gets to open a folder of a phone: its parsing name, if it is one."""
    parsing = node.parsing
    if (not node.folder or node.stream or not parsing.upper().startswith(THIS_PC + "\\")
            or '"' in parsing or parsing.endswith("\\") or "\x00" in parsing):
        raise RevealError("failed")
    return parsing


def reveal_in(ns, device_id: str | None, device_name: str | None, parts: list[str], expired) -> dict:
    """Find ``parts`` below the phone in the namespace ``ns`` and show it. ``expired()``: given up?"""
    folder = find_device(ns.children(ns.this_pc()), device_id, device_name)
    for part in parts[:-1]:
        found = [c for c in ns.children(folder) if c.folder and _is(c, part)]
        if len(found) > 1:
            raise RevealError("folder_ambiguous")
        if not found:
            raise RevealError("folder_not_found")
        folder = found[0]
    files = [c for c in ns.children(folder) if _is(c, parts[-1])]
    argument = None if len(files) == 1 else folder_argument(folder)
    if expired():  # the request has already been answered: open nothing any more
        raise RevealError("timeout")
    before = foreground.explorer_windows()
    if argument is None:
        ns.select(folder, files[0])
    else:
        ns.open_folder(folder, argument)
    # Explorer's title is the name of the folder: that is how a reused window is found
    foreground.focus_explorer_async(before, folder.names[0] if folder.names else "")
    return {"selected": argument is None}


# ---------------------------------------------------------------- in a thread of its own
_busy = threading.Lock()


def make_namespace():
    """The real shell namespace (tests replace this)."""
    return ComNamespace()


def reveal_phone_file(source, path: str, timeout: float = TIMEOUT) -> dict:
    """Open the folder of ``path`` on the phone ``source`` in Explorer and select the file there.

    ``source`` is a connected phone source of the server (``device_id`` comes from it), ``path``
    an index path relative to the phone ("<storage>/DCIM/Camera/x.jpg") that the server took
    from its own index or scan result. Returns ``{"selected": bool}``: False if the file was
    not found in the folder and only the folder was opened. Raises RevealError, InvalidPathError.
    """
    parts = clean_path(path).split("/")
    if getattr(source, "type", None) != "mtp":
        raise RevealError("not_a_phone")
    if len(parts) < 2:  # files are in a storage of the phone, never beside them
        raise RevealError("folder_not_found")
    if not available():
        raise RevealError("unsupported")
    if not _busy.acquire(blocking=False):
        raise RevealError("busy")
    device_id, name = getattr(source, "device_id", None), getattr(source, "name", None)
    given_up, done, box = threading.Event(), threading.Event(), {}

    def run() -> None:
        try:
            with make_namespace() as ns:
                try:
                    box["result"] = reveal_in(ns, device_id, name, parts, given_up.is_set)
                except RevealError as exc:
                    box["error"] = exc.reason
                except Exception as exc:  # noqa: BLE001 - COM errors of a phone that went away, ...
                    traceback.clear_frames(exc.__traceback__)  # its shell items go now, while COM is there
                    log.warning("could not show a file of a phone in Explorer", exc_info=True)
                    box["error"] = "failed"
        except Exception:  # noqa: BLE001 - COM could not be initialised
            log.warning("no shell namespace", exc_info=True)
            box["error"] = "failed"
        finally:
            _busy.release()  # only now: a hanging phone keeps the next try out
            done.set()

    try:
        threading.Thread(target=run, name="sizeseeker-reveal", daemon=True).start()
    except BaseException:
        _busy.release()
        raise
    if not done.wait(timeout):
        given_up.set()
        raise RevealError("timeout")
    if "error" in box:
        raise RevealError(box["error"])
    return box["result"]


# ---------------------------------------------------------------- the real shell namespace (Windows)
SIGDN_NORMALDISPLAY = 0
SIGDN_DESKTOPABSOLUTEPARSING = 0x80028000
SIGDN_PARENTRELATIVEEDITING = 0x80031001
SFGAO_STREAM = 0x00400000
SFGAO_FOLDER = 0x20000000
SICHINT_CANONICAL = 0x10000000
BHID_ENUM_ITEMS = "{94F60519-2850-4924-AA5A-D15E84868039}"
PKEY_FILE_NAME = ("{41CF5AE0-F75A-4806-BD87-59C7D9248EB9}", 100)
_com = None


def _interfaces():
    """IShellItem, IShellItem2, IEnumShellItems and PROPERTYKEY, made once."""
    global _com
    if _com is not None:
        return _com
    from ctypes import HRESULT, POINTER, Structure, c_uint, c_ulong, c_void_p
    from ctypes.wintypes import DWORD

    from comtypes import COMMETHOD, GUID, IUnknown

    class PROPERTYKEY(Structure):
        _fields_ = [("fmtid", GUID), ("pid", DWORD)]

    class IShellItem(IUnknown):
        _iid_ = GUID("{43826D1E-E718-42EE-BC55-A1E261C37BFE}")

    IShellItem._methods_ = [
        COMMETHOD([], HRESULT, "BindToHandler", (["in"], c_void_p, "pbc"), (["in"], POINTER(GUID), "bhid"),
                  (["in"], POINTER(GUID), "riid"), (["out"], POINTER(POINTER(IUnknown)), "ppv")),
        COMMETHOD([], HRESULT, "GetParent", (["out"], POINTER(POINTER(IShellItem)), "ppsi")),
        COMMETHOD([], HRESULT, "GetDisplayName", (["in"], c_ulong, "sigdnName"),
                  (["out"], POINTER(c_void_p), "ppszName")),
        COMMETHOD([], HRESULT, "GetAttributes", (["in"], c_ulong, "sfgaoMask"),
                  (["out"], POINTER(c_ulong), "psfgaoAttribs")),
        COMMETHOD([], HRESULT, "Compare", (["in"], POINTER(IShellItem), "psi"), (["in"], c_ulong, "hint"),
                  (["out"], POINTER(ctypes.c_int), "piOrder")),
    ]

    class IShellItem2(IShellItem):
        _iid_ = GUID("{7E9FB0D3-919F-4307-AB2E-9B1860310C93}")
        _methods_ = [  # only GetString is called; the others keep the places in the table
            COMMETHOD([], HRESULT, "GetPropertyStore", (["in"], c_void_p), (["in"], c_void_p), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "GetPropertyStoreWithCreateObject", (["in"], c_void_p), (["in"], c_void_p),
                      (["in"], c_void_p), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "GetPropertyStoreForKeys", (["in"], c_void_p), (["in"], c_uint),
                      (["in"], c_void_p), (["in"], c_void_p), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "GetPropertyDescriptionList", (["in"], c_void_p), (["in"], c_void_p),
                      (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "Update", (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "GetProperty", (["in"], c_void_p), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "GetCLSID", (["in"], c_void_p), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "GetFileTime", (["in"], c_void_p), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "GetInt32", (["in"], c_void_p), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "GetString", (["in"], POINTER(PROPERTYKEY), "key"),
                      (["out"], POINTER(c_void_p), "ppsz")),
            COMMETHOD([], HRESULT, "GetUInt32", (["in"], c_void_p), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "GetUInt64", (["in"], c_void_p), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "GetBool", (["in"], c_void_p), (["in"], c_void_p)),
        ]

    class IEnumShellItems(IUnknown):
        _iid_ = GUID("{70629033-E363-4A28-A567-0DB78006E6D7}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Next", (["in"], c_ulong, "celt"),
                      (["out"], POINTER(POINTER(IShellItem)), "rgelt"), (["out"], POINTER(c_ulong), "pceltFetched")),
            COMMETHOD([], HRESULT, "Skip", (["in"], c_ulong, "celt")),
            COMMETHOD([], HRESULT, "Reset"),
            COMMETHOD([], HRESULT, "Clone", (["out"], POINTER(POINTER(IUnknown)), "ppenum")),
        ]

    shell32, ole32 = ctypes.windll.shell32, ctypes.windll.ole32
    shell32.SHCreateItemFromParsingName.argtypes = [ctypes.c_wchar_p, c_void_p, POINTER(GUID),
                                                    POINTER(POINTER(IShellItem))]
    shell32.SHCreateItemFromParsingName.restype = HRESULT
    shell32.SHGetIDListFromObject.argtypes = [c_void_p, POINTER(c_void_p)]
    shell32.SHGetIDListFromObject.restype = HRESULT
    shell32.SHOpenFolderAndSelectItems.argtypes = [c_void_p, c_uint, POINTER(c_void_p), c_ulong]
    shell32.SHOpenFolderAndSelectItems.restype = HRESULT
    ole32.CoTaskMemFree.argtypes = [c_void_p]
    ole32.CoTaskMemFree.restype = None
    _com = (IShellItem, IShellItem2, IEnumShellItems, PROPERTYKEY, GUID)
    return _com


class ComNamespace:
    """The shell namespace of Windows, used in the thread that entered it (COM in STA)."""

    def __enter__(self) -> ComNamespace:
        import comtypes

        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
        self._items: list = []
        return self

    def __exit__(self, *exc) -> None:
        import comtypes

        self._items.clear()  # every shell item released before COM goes
        comtypes.CoUninitialize()

    # -- reading
    def item(self, parsing: str):
        IShellItem = _interfaces()[0]
        item = ctypes.POINTER(IShellItem)()
        ctypes.windll.shell32.SHCreateItemFromParsingName(parsing, None, ctypes.byref(IShellItem._iid_),
                                                          ctypes.byref(item))
        return item

    def node(self, item) -> Node:
        self._items.append(item)
        names = [self._name(item, SIGDN_NORMALDISPLAY), self._name(item, SIGDN_PARENTRELATIVEEDITING),
                 self._file_name(item)]
        attributes = item.GetAttributes(SFGAO_FOLDER | SFGAO_STREAM)
        return Node(tuple(dict.fromkeys(n for n in names if n)), self._name(item, SIGDN_DESKTOPABSOLUTEPARSING) or "",
                    bool(attributes & SFGAO_FOLDER), bool(attributes & SFGAO_STREAM), item)

    def this_pc(self) -> Node:
        return self.node(self.item(THIS_PC))

    def children(self, node: Node) -> list[Node]:
        _item, _item2, IEnumShellItems, _key, GUID = _interfaces()
        unknown = node.handle.BindToHandler(None, GUID(BHID_ENUM_ITEMS), IEnumShellItems._iid_)
        items = unknown.QueryInterface(IEnumShellItems)
        found = []
        while True:
            child, fetched = items.Next(1)
            if not fetched or not child:
                return found
            try:
                found.append(self.node(child))
            except Exception:  # noqa: BLE001 - one item that does not answer is not the one wanted
                log.info("skipped a shell item", exc_info=True)

    @staticmethod
    def _text(pointer) -> str | None:
        if not pointer:
            return None
        try:
            return ctypes.wstring_at(pointer)
        finally:
            ctypes.windll.ole32.CoTaskMemFree(pointer)

    def _name(self, item, sigdn: int) -> str | None:
        try:
            return self._text(item.GetDisplayName(sigdn))
        except Exception:  # noqa: BLE001 - not every item has every kind of name
            return None

    def _file_name(self, item) -> str | None:
        _item, IShellItem2, _enum, PROPERTYKEY, GUID = _interfaces()
        try:
            key = PROPERTYKEY(GUID(PKEY_FILE_NAME[0]), PKEY_FILE_NAME[1])
            return self._text(item.QueryInterface(IShellItem2).GetString(ctypes.byref(key)))
        except Exception:  # noqa: BLE001 - a phone, a drive: may have none
            return None

    # -- showing
    def _id_list(self, node: Node) -> int:
        pidl = ctypes.c_void_p()
        ctypes.windll.shell32.SHGetIDListFromObject(ctypes.cast(node.handle, ctypes.c_void_p), ctypes.byref(pidl))
        return pidl.value

    def select(self, folder: Node, file: Node) -> None:
        """Opens ``folder`` in Explorer (or a window that shows it) with ``file`` selected."""
        lists = []
        try:
            lists = [self._id_list(folder), self._id_list(file)]
            ctypes.windll.shell32.SHOpenFolderAndSelectItems(lists[0], 1, (ctypes.c_void_p * 1)(lists[1]), 0)
        finally:
            for pidl in lists:
                ctypes.windll.ole32.CoTaskMemFree(pidl)

    def open_folder(self, folder: Node, argument: str) -> None:
        """Opens ``folder`` itself, by the parsing name :func:`folder_argument` checked."""
        again = self.item(argument)  # the name must lead to this very folder, and to a folder
        attributes = again.GetAttributes(SFGAO_FOLDER | SFGAO_STREAM)
        if again.Compare(folder.handle, SICHINT_CANONICAL) != 0 or attributes & (SFGAO_FOLDER | SFGAO_STREAM) != SFGAO_FOLDER:
            raise RevealError("failed")
        # '"' is not in it (folder_argument), so the quoting cannot be broken out of
        subprocess.Popen(f'explorer "{argument}"')  # noqa: S603 - fixed program, a folder of the shell
