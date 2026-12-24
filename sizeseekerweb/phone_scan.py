"""Phones analysed like a drive: every folder and every file of a phone, read once into memory.

A scan walks the phone with :meth:`media_sources.MtpSource.walk`, the read-only way the media
index uses as well (the device opened with GENERIC_READ, folders listed one after the other).
Unlike the drive scanner (:mod:`scanner`), which only keeps files of 1 MiB and more, a phone scan
keeps every file with its name and size: browsing it later never asks the phone again, and a folder
shows all its files. That costs about 170 bytes per file (a tuple of size and name), some 17 MB for
100,000 files, and is only kept in memory: results do not survive a restart of the app, like those
of drives.

:data:`wpd.LOCK` is only held while one folder is listed, as during media indexing. A scan never
starts while a run of :mod:`media_transfer` (copying, checking, moving, deleting originals) or the
media index is busy with the same phone, and it ends itself after the folder it is listing if one
of them starts meanwhile: those always come first and only ever wait for that one listing.

Paths are relative to the phone, "/"-separated, the first part the storage, names as in the index
(:func:`media_sources.index_name`). The browser names folders and files by such paths only, and
only those in the scan result are accepted.
"""

from __future__ import annotations

import heapq
import logging
import threading
import time
from collections.abc import Iterator, Mapping
from types import MappingProxyType

from fastapi import APIRouter, Path, Query
from pydantic import BaseModel

from . import shell_reveal, system
from .media_index import SOURCE_ID, InvalidPathError, clean_path

log = logging.getLogger(__name__)

_NO_CHILDREN: Mapping[str, "PhoneFolder"] = MappingProxyType({})
MAX_KEPT = 4  # results of so many phones are kept
CONNECTED_TTL = 5.0  # seconds a look at the connected phones is used again
PHONE_ID = Path(..., max_length=64)
BUSY = {  # reason -> message; the same codes say why a scan was stopped
    "phone_in_run": "A copy, check or move run is going on with this phone",
    "phone_deleting": "Originals are being deleted from this phone",
    "phone_indexing": "This phone is being indexed for the media gallery",
}


class UnknownPhoneError(LookupError):
    """No such phone: neither connected nor scanned."""


class PhoneDisconnectedError(RuntimeError):
    """The phone is not connected."""


class PhoneScanBusyError(RuntimeError):
    """This phone is being scanned already."""


class PhoneBusyError(RuntimeError):
    """Something of the media part is busy with this phone; ``reason`` is a key of :data:`BUSY`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class NotScannedError(LookupError):
    """There is no finished scan of this phone."""


class NotInResultError(LookupError):
    """The path is not in the scan result."""


class PhoneFolder:
    """One folder of a phone. ``file_list``: (size, name) of every file in it."""

    __slots__ = ("name", "parent", "children", "file_list", "own_size", "own_files", "size", "files", "dirs",
                 "error", "errors")

    def __init__(self, name: str, parent: "PhoneFolder | None") -> None:
        self.name = name
        self.parent = parent
        self.children: Mapping[str, PhoneFolder] = _NO_CHILDREN
        self.file_list: tuple[tuple[int, str], ...] = ()
        self.own_size = self.own_files = 0
        self.size = self.files = self.dirs = 0  # whole subtree, once the scan is done
        self.error = False  # the phone did not list it (completely): locked or a read error
        self.errors = 0  # such folders in the subtree, including this one


class PhoneScan:
    """One scan of one phone; :meth:`run` in a thread of its own."""

    def __init__(self, source, busy) -> None:
        """``busy()``: the reason why the scan has to give way now, or None."""
        self.source, self._busy = source, busy
        self.source_id, self.name = source.id, source.name
        total, free = source.space()
        self.total, self.free = total, free  # as the phone said when the scan started
        self.root = PhoneFolder("", None)
        self.state = "pending"  # pending | running | done | cancelled | error
        self.error_message: str | None = None
        self.stopped_by: str | None = None  # a key of BUSY: ended itself because of it
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.dirs_done = self.files_done = self.bytes_done = 0
        self.current = ""
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._folders: dict[str, PhoneFolder] = {"": self.root}  # only while scanning

    @property
    def finished(self) -> bool:
        return self.state in ("done", "cancelled", "error")

    def cancel(self) -> None:
        self._cancel.set()

    def _progress(self, path: str) -> None:
        with self._lock:
            self.current = path

    def run(self) -> None:
        self.state = "running"
        self.started_at = time.time()
        try:
            walker = self.source.walk(self._cancel, self._progress, None)  # every file, not only media
            try:
                for listing in walker:
                    if self._cancel.is_set():
                        break
                    self._add(listing)
                    reason = self._busy()
                    if reason is not None:  # a run or the index came: it gets the phone after this folder
                        self.stopped_by = reason
                        self._cancel.set()
            finally:
                walker.close()  # closes the device at once
            if self._cancel.is_set():
                self.state = "cancelled"
            else:
                _aggregate(self.root)
                self.state = "done"
        except Exception as exc:  # noqa: BLE001 - COM errors of a locked or unplugged phone, reported to the UI
            log.warning("scanning the phone %s failed", system.one_line(self.name), exc_info=True)
            self.state = "error"
            self.error_message = str(exc) or type(exc).__name__
        finally:
            self._folders = {}
            self.finished_at = time.time()

    def _folder(self, path: str) -> PhoneFolder:
        node = self._folders.get(path)
        if node is None:  # the walk lists parents first; only a strange answer gets here
            parent_path, _, name = path.rpartition("/")
            parent = self._folder(parent_path)
            node = PhoneFolder(name, parent)
            if parent.children is _NO_CHILDREN:
                parent.children = {}
            parent.children[name] = node
            self._folders[path] = node
        return node

    def _add(self, listing) -> None:
        """A folder of the walk. Two folders with the same name side by side (MTP allows that) become one."""
        node = self._folder(listing.path)
        files = tuple((f.size or 0, f.name) for f in listing.files)
        size = sum(s for s, _ in files)
        node.file_list += files
        node.own_size += size
        node.own_files += len(files)
        node.error = node.error or bool(listing.error)
        with self._lock:
            self.dirs_done += 1
            self.files_done += len(files)
            self.bytes_done += size

    # ------------------------------------------------------------------ results
    @property
    def used(self) -> int | None:
        return self.total - self.free if self.total is not None and self.free is not None else None

    @property
    def hidden(self) -> int | None:
        """Bytes the phone says are used, but did not show: Android/data, Android/obb, the system, ...

        None unless the scan is done and that is more than nothing.
        """
        used = self.used
        if self.state != "done" or used is None or used - self.root.size <= 0:
            return None
        return used - self.root.size

    def find(self, path: str) -> PhoneFolder | None:
        node = self.root
        for part in path.split("/") if path else ():
            node = node.children.get(part)
            if node is None:
                return None
        return node

    def has_file(self, path: str) -> bool:
        folder, _, name = path.rpartition("/")
        node = self.find(folder)
        return node is not None and any(n == name for _, n in node.file_list)

    def largest_files(self, path: str, limit: int) -> list[tuple[int, str]]:
        """Largest files below ``path``, all sizes: [(size, path)]."""
        start = self.find(path)
        if start is None:
            return []
        heap: list[tuple[int, str]] = []
        for dir_path, node in _iter_with_paths(start, path):
            for size, name in node.file_list:
                item = (size, f"{dir_path}/{name}" if dir_path else name)
                if len(heap) < limit:
                    heapq.heappush(heap, item)
                elif item > heap[0]:
                    heapq.heapreplace(heap, item)
        return sorted(heap, reverse=True)

    def status(self) -> dict:
        with self._lock:
            progress = {"dirs": self.dirs_done, "files": self.files_done, "bytes": self.bytes_done,
                        "current": self.current}
        return {
            "source": self.source_id,
            "root": self.name,
            "state": self.state,
            "error": self.error_message,
            "stopped_by": self.stopped_by,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "progress": progress,
            "errors": self.root.errors if self.state == "done" else None,
        }


def _iter_with_paths(node: PhoneFolder, path: str) -> Iterator[tuple[str, PhoneFolder]]:
    stack = [(path, node)]
    while stack:
        p, n = stack.pop()
        yield p, n
        stack.extend((f"{p}/{c.name}" if p else c.name, c) for c in n.children.values())


def _aggregate(root: PhoneFolder) -> None:
    """Totals of every subtree, bottom-up (iterative: trees can be deep)."""
    order: list[PhoneFolder] = []
    stack = [root]
    while stack:
        node = stack.pop()
        order.append(node)
        stack.extend(node.children.values())
    for node in reversed(order):
        size, files, dirs, errors = node.own_size, node.own_files, 0, int(node.error)
        for child in node.children.values():
            size += child.size
            files += child.files
            dirs += 1 + child.dirs
            errors += child.errors
        node.size, node.files, node.dirs, node.errors = size, files, dirs, errors


# ---------------------------------------------------------------- manager
class PhoneScanManager:
    """At most one scan per phone; keeps the last finished result of each (a few phones)."""

    def __init__(self, media, clock=time.monotonic) -> None:
        """``media``: the MediaIndexManager; its sources, its index runs and its ``transfers``."""
        self.media = media
        self._clock = clock
        self._lock = threading.Lock()
        self._scans: dict[str, PhoneScan] = {}  # the last one started, per phone
        self._done: dict[str, PhoneScan] = {}  # the last finished one, oldest first
        self._seen: tuple[float, set[str]] = (float("-inf"), set())  # when, connected phones

    @staticmethod
    def check_id(source_id: str) -> None:
        if not (source_id.startswith("mtp-") and SOURCE_ID.match(source_id)):
            raise UnknownPhoneError(source_id)

    def _phones(self) -> dict:
        found = {s.id: s for s in self.media.provider.sources() if s.type == "mtp" and s.connected}
        self._seen = (self._clock(), set(found))
        return found

    def connected(self, source_id: str) -> bool:
        stamp, ids = self._seen
        if self._clock() - stamp >= CONNECTED_TTL:
            ids = set(self._phones())
        return source_id in ids

    def busy(self, source_id: str) -> str | None:
        """Why a scan of this phone must not run now: a run, a deletion or the media index. Reads only."""
        if self.media.indexing == source_id:
            return "phone_indexing"
        transfers = getattr(self.media, "transfers", None)
        run = transfers.run if transfers is not None else None
        if run is None:
            return None
        if not run.finished and any(f.source == source_id for f in run.files):
            return "phone_in_run"
        deletion = run.deletion
        if deletion is not None and not deletion.finished and any(f.source == source_id for f in deletion.files):
            return "phone_deleting"
        return None

    def start(self, source_id: str) -> PhoneScan:
        self.check_id(source_id)
        source = self._phones().get(source_id)
        with self._lock:
            running = self._scans.get(source_id)
            if running is not None and not running.finished:
                raise PhoneScanBusyError(source_id)
            if source is None:  # unplugged, locked, or never there: the id alone cannot tell
                raise PhoneDisconnectedError(source_id)
            reason = self.busy(source_id)
            if reason is not None:
                raise PhoneBusyError(reason)
            scan = PhoneScan(source, lambda: self.busy(source_id))
            self._scans[source_id] = scan
        threading.Thread(target=self._run, args=(scan,), name="sizeseeker-phone-scan", daemon=True).start()
        return scan

    def _run(self, scan: PhoneScan) -> None:
        scan.run()
        if scan.state != "done":
            return  # the result before stays
        with self._lock:
            self._done.pop(scan.source_id, None)
            self._done[scan.source_id] = scan
            while len(self._done) > MAX_KEPT:
                del self._done[next(iter(self._done))]

    def cancel(self, source_id: str) -> bool:
        self.check_id(source_id)
        scan = self._scans.get(source_id)
        if scan is None or scan.finished:
            return False
        scan.cancel()
        return True

    def wait(self, source_id: str, timeout: float = 30) -> None:
        """Until the scan of this phone has finished and its result is in place (tests)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            scan = self._scans.get(source_id)
            if scan is None or (scan.finished and (scan.state != "done" or self._done.get(source_id) is scan)):
                return
            time.sleep(0.01)

    def status(self, source_id: str) -> dict:
        self.check_id(source_id)
        scan, done = self._scans.get(source_id), self._done.get(source_id)
        return {"scan": scan.status() if scan is not None else None,
                "result": _times(done) if done is not None else None,
                "connected": self.connected(source_id)}

    def result(self, source_id: str) -> PhoneScan:
        self.check_id(source_id)
        scan = self._done.get(source_id)
        if scan is None:
            raise NotScannedError(source_id)
        return scan

    def results(self) -> list[dict]:
        """The finished results, oldest first: phones that can be browsed, also unplugged ones. Asks no phone."""
        with self._lock:
            done = list(self._done.values())
        return [{"source": scan.source_id, **_times(scan)} for scan in done]

    # ------------------------------------------------------------------ reading a result
    def folder(self, source_id: str, path: str) -> dict:
        scan = self.result(source_id)
        path = clean_path(path)
        node = scan.find(path)
        if node is None:
            raise NotInResultError(path)
        entries = []
        for child in node.children.values():
            entries.append({"name": child.name, "path": f"{path}/{child.name}" if path else child.name, "kind": "dir",
                            "size": child.size, "files": child.files, "dirs": child.dirs, "errors": child.errors})
        for size, name in node.file_list:
            entries.append({"name": name, "path": f"{path}/{name}" if path else name, "kind": system.file_kind(name),
                            "size": size, "files": None, "dirs": None, "errors": None})
        known = sum(e["size"] for e in entries)
        for e in entries:  # not rounded: the page rounds once, like the shares of the treemap
            e["percent"] = e["size"] * 100 / known if known else None
        parent = path.rpartition("/")[0] if path else None
        return {
            "source": source_id,
            "phone": scan.name,
            "path": path,
            "name": node.name or scan.name,
            "parent": parent,
            "scanned": True,
            "scan": _times(scan),
            "size": node.size,
            "files": node.files,
            "dirs": node.dirs,
            "errors": node.errors,
            "hidden": scan.hidden if not path else None,  # what the phone did not show belongs to no folder
            "used": scan.used if not path else None,
            "connected": self.connected(source_id),
            "reveal": shell_reveal.available(),
            "entries": entries,
        }

    def largest(self, source_id: str, path: str, limit: int) -> list[dict]:
        scan = self.result(source_id)
        path = clean_path(path)
        if scan.find(path) is None:
            raise NotInResultError(path)
        return [{"path": p, "name": p.rpartition("/")[2], "kind": system.file_kind(p), "size": s}
                for s, p in scan.largest_files(path, limit)]

    def reveal(self, source_id: str, path: str) -> dict:
        """A folder or file of the result in Explorer: the folder above it opened, it selected there."""
        scan = self.result(source_id)
        path = clean_path(path)
        if not path or (scan.find(path) is None and not scan.has_file(path)):
            raise NotInResultError(path)
        source = self._phones().get(source_id)
        if source is None:
            raise PhoneDisconnectedError(source_id)
        return shell_reveal.reveal_phone_file(source, path)


def _times(scan: PhoneScan) -> dict:
    """When the result was made; the duration is for measuring a real phone."""
    duration = scan.finished_at - scan.started_at if scan.finished_at and scan.started_at else None
    return {"root": scan.name, "started_at": scan.started_at, "finished_at": scan.finished_at, "duration": duration}


# ---------------------------------------------------------------- API
class RevealBody(BaseModel):
    path: str


def phone_scan_router(phones: PhoneScanManager, error) -> APIRouter:
    """``/api/phone-scans`` and ``/api/phone-scans/<phone id>...``; ``error(status, code, message)`` comes from app.py."""
    router = APIRouter(prefix="/api/phone-scans")

    def call(fn):
        try:
            return fn()
        except UnknownPhoneError:
            raise error(404, "not_found", "Unknown phone") from None
        except InvalidPathError:
            raise error(400, "invalid_path", "Path must be relative to the phone") from None
        except PhoneDisconnectedError:
            raise error(409, "source_disconnected", "The phone is not connected") from None
        except PhoneScanBusyError:
            raise error(409, "phone_scan_running", "This phone is being scanned already") from None
        except PhoneBusyError as exc:
            raise error(409, exc.reason, BUSY[exc.reason]) from None
        except NotScannedError:
            raise error(409, "not_scanned", "The phone has not been scanned yet") from None
        except NotInResultError:
            raise error(404, "not_found", "Not in the scan of this phone") from None
        except shell_reveal.RevealError as exc:
            status, message = shell_reveal.REASONS[exc.reason]
            raise error(status, exc.reason, message) from None

    @router.get("")
    def results():
        """The phones with a finished scan, for the drives page: those stay there when unplugged. Reads only."""
        return phones.results()

    @router.post("/{source_id}", status_code=202)
    def start(source_id: str = PHONE_ID):
        return call(lambda: phones.start(source_id)).status()

    @router.get("/{source_id}")
    def status(source_id: str = PHONE_ID):
        return call(lambda: phones.status(source_id))

    @router.delete("/{source_id}")
    def cancel(source_id: str = PHONE_ID):
        return {"cancelled": call(lambda: phones.cancel(source_id))}

    @router.get("/{source_id}/folder")
    def folder(source_id: str = PHONE_ID, path: str = Query("", max_length=4096)):
        return call(lambda: phones.folder(source_id, path))

    @router.get("/{source_id}/largest")
    def largest(source_id: str = PHONE_ID, path: str = Query("", max_length=4096),
                limit: int = Query(50, ge=1, le=500)):
        return call(lambda: phones.largest(source_id, path, limit))

    @router.post("/{source_id}/reveal")
    def reveal(body: RevealBody, source_id: str = PHONE_ID):
        """Opens nothing but Explorer at a folder of the phone; never a file. Only paths of the result."""
        result = call(lambda: phones.reveal(source_id, body.path))
        return {"ok": True, "selected": result["selected"]}

    return router
