"""Media index: one SQLite file per source, separate from the search index.

``<data dir>/media/<source id>/index.sqlite`` holds the folders that contain
media (directly or further down) and their image/video files. A run builds
``index.sqlite.new`` next to it and swaps it in at the end, so the previous
index stays readable until then and also while the source is unplugged.

The object ids of a phone are those of the moment it was indexed. It gives out
new ones when it is plugged in again, so they are only a hint for
:class:`media_sources.PhoneFiles` and must never be used directly.

Only the data folder is written. Sources are read through
:mod:`media_sources` (``os.scandir`` / read-only WPD).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable

from .media_names import (
    date_unreliable,
    detect_scheme,
    match_sidecars,
    media_kind,
    parse_name,
    sidecar_info,
    sort_entries,
)
from .media_sources import FolderListing, MediaSource, SourceRegistry, path_allowed

log = logging.getLogger(__name__)

FORMAT_VERSION = 1
INDEX_FILE = "index.sqlite"
SOURCE_ID = re.compile(r"^(vol|dir|mtp)-[0-9a-f]{8,40}$")
MAX_PATH_LENGTH = 4096

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE folders (
    id INTEGER PRIMARY KEY, parent INTEGER, path TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
    object_id TEXT, scheme TEXT,
    media INTEGER NOT NULL DEFAULT 0, bytes INTEGER NOT NULL DEFAULT 0,
    total_media INTEGER NOT NULL DEFAULT 0, total_bytes INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX folders_parent ON folders(parent);
CREATE TABLE files (
    id INTEGER PRIMARY KEY, folder INTEGER NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL,
    mtime REAL, kind TEXT NOT NULL, scheme TEXT, recording INTEGER, chapter INTEGER, taken TEXT,
    thm TEXT, lrv TEXT, object_id TEXT, thm_object_id TEXT, lrv_object_id TEXT
);
CREATE INDEX files_folder ON files(folder);
"""


class MediaIndexBusyError(RuntimeError):
    """A media index run is already going on."""


class UnknownSourceError(KeyError):
    """No such source (neither connected nor indexed)."""


class SourceDisconnectedError(RuntimeError):
    """The source is known but not connected right now."""


class NotIndexedError(RuntimeError):
    """The source has no media index yet."""


class FolderNotFoundError(KeyError):
    """The path is not in the media index."""


class InvalidPathError(ValueError):
    """The path is not a plain relative path."""


def _wanted(name: str) -> bool:
    return media_kind(name) is not None or sidecar_info(name) is not None


# ---------------------------------------------------------------- building
class MediaIndexBuild:
    """One run over one source into ``target`` (a fresh SQLite file)."""

    def __init__(self, source: MediaSource, target: Path) -> None:
        self.source = source
        self.description = source.describe()
        self.target = target
        self.state = "pending"  # pending | running | done | cancelled | error
        self.error_message: str | None = None
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.settled = False  # after the run: its file is in place, or removed (MediaIndexManager._run)
        self.folders = self.files = self.bytes = self.errors = 0
        self.current = ""
        self._lock = threading.Lock()
        self._cancel = threading.Event()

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
        db = None
        try:
            self.target.parent.mkdir(parents=True, exist_ok=True)  # data dir only
            if self.target.exists():
                os.remove(self.target)  # leftover of a crashed run, data dir only
            db = sqlite3.connect(self.target)
            db.execute("PRAGMA journal_mode=MEMORY")
            db.execute("PRAGMA synchronous=OFF")
            db.executescript(SCHEMA)
            self._fill(db)
            if self._cancel.is_set():
                self.state = "cancelled"
                return
            self.finished_at = time.time()
            meta = {
                "version": FORMAT_VERSION,
                "source": self.description,
                "created_at": self.finished_at,
                "duration": self.finished_at - self.started_at,
                "folders": self.folders,
                "files": self.files,
                "bytes": self.bytes,
                "errors": self.errors,
            }
            db.execute("INSERT INTO meta VALUES ('info', ?)", (json.dumps(meta),))
            db.commit()
            self.state = "done"
        except Exception as exc:  # noqa: BLE001 - reported to the UI
            log.exception("media indexing failed")
            self.state = "error"
            self.error_message = str(exc) or type(exc).__name__
        finally:
            if db is not None:
                db.close()
            self.finished_at = self.finished_at or time.time()

    def _fill(self, db: sqlite3.Connection) -> None:
        ids: dict[str, int] = {}
        tree: dict[int, list] = {}  # id -> [parent, media, bytes]
        walker = self.source.walk(self._cancel, self._progress, _wanted)
        try:
            for listing in walker:
                if self._cancel.is_set():
                    return
                self._add_folder(db, listing, ids, tree)
        finally:
            walker.close()  # releases an open MTP device at once
        # totals over the subtree: children always have larger ids than their parent
        totals = {fid: [media, size] for fid, (_p, media, size) in tree.items()}
        for fid in sorted(tree, reverse=True):
            parent = tree[fid][0]
            if parent is not None:
                totals[parent][0] += totals[fid][0]
                totals[parent][1] += totals[fid][1]
        db.executemany("UPDATE folders SET total_media = ?, total_bytes = ? WHERE id = ?",
                       ((m, b, fid) for fid, (m, b) in totals.items()))
        db.execute("DELETE FROM folders WHERE total_media = 0 AND parent IS NOT NULL")
        self.folders = db.execute("SELECT COUNT(*) FROM folders").fetchone()[0]

    def _add_folder(self, db, listing: FolderListing, ids: dict, tree: dict) -> None:
        path = listing.path
        if path in ids:  # MTP allows two folders with the same name
            with self._lock:
                self.errors += 1
            return
        parent_path, _, name = path.rpartition("/")
        parent = ids.get(parent_path) if path else None
        if path and parent is None:
            parent = ids.get("")
        names = [f.name for f in listing.files]
        by_name = {f.name: f for f in listing.files}
        sidecars = match_sidecars(names)
        cur = db.execute(
            "INSERT INTO folders (parent, path, name, object_id, scheme) VALUES (?, ?, ?, ?, ?)",
            (parent, path, name or "", listing.object_id, detect_scheme(names)),
        )
        folder_id = cur.lastrowid
        ids[path] = folder_id
        rows = []
        media = size = 0
        for f in listing.files:
            kind = media_kind(f.name)
            if kind is None:
                continue
            info = parse_name(f.name)
            side = sidecars.get(f.name, {})
            thm, lrv = side.get("thm"), side.get("lrv")
            rows.append((
                folder_id, f.name, f.size, f.mtime, kind, info.scheme, info.recording, info.chapter,
                info.taken.isoformat() if info.taken else None, thm, lrv, f.object_id,
                by_name[thm].object_id if thm else None, by_name[lrv].object_id if lrv else None,
            ))
            media += 1
            size += f.size
        db.executemany(
            "INSERT INTO files (folder, name, size, mtime, kind, scheme, recording, chapter, taken, thm, lrv,"
            " object_id, thm_object_id, lrv_object_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        db.execute("UPDATE folders SET media = ?, bytes = ? WHERE id = ?", (media, size, folder_id))
        tree[folder_id] = [parent, media, size]
        with self._lock:
            self.folders += 1
            self.files += media
            self.bytes += size
            self.errors += listing.error

    def status(self) -> dict:
        with self._lock:
            now = self.finished_at if self.finished else time.time()
            return {
                "state": self.state,
                "error": self.error_message,
                "source": self.description["id"],
                "name": self.description["name"],
                "started_at": self.started_at,
                "finished_at": self.finished_at if self.finished else None,
                "duration": (now - self.started_at) if self.started_at else 0.0,
                "folders": self.folders,
                "files": self.files,
                "bytes": self.bytes,
                "errors": self.errors,
                "current": self.current,
            }


# ---------------------------------------------------------------- manager
class MediaIndexManager:
    """Owns all media indexes in ``<data_dir>/media``; one run at a time."""

    def __init__(self, data_dir: Path, sources_provider: SourceRegistry | None = None) -> None:
        self.base = Path(data_dir) / "media"
        self.provider = sources_provider or SourceRegistry(self.base / "sources.json")
        self.build: MediaIndexBuild | None = None
        self._lock = threading.RLock()  # runs and file swaps
        self._read_lock = threading.Lock()  # no reader may hold the file while it is replaced
        self.on_indexed: Callable[[str], None] | None = None  # called with the source id after a run
        self.previews = None  # media_preview.PreviewManager, registers itself
        self._discard_unfinished()

    def _discard_unfinished(self) -> None:
        """The files of runs the app did not outlive (Ctrl+C or "Quit" during one, a crash).

        None counts as an index, and the next run of its source would remove it first anyway.
        """
        try:
            names = os.listdir(self.base)
        except OSError:  # no media folder yet
            return
        for name in names:
            if not SOURCE_ID.match(name):
                continue
            unfinished = self.base / name / (INDEX_FILE + ".new")
            try:
                os.remove(unfinished)  # our own unfinished file in the data dir
            except FileNotFoundError:  # nothing left over
                pass
            except OSError as exc:  # the next run of the source removes it first, or says why it cannot
                log.warning("unfinished media index %s not removed: %s", unfinished, exc)

    def _index_file(self, source_id: str) -> Path:
        if not SOURCE_ID.match(source_id):
            raise UnknownSourceError(source_id)
        return self.base / source_id / INDEX_FILE

    @property
    def indexing(self) -> str | None:
        """Id of the source being indexed right now."""
        build = self.build
        return build.description["id"] if build is not None and not build.finished else None

    # -- sources
    def _stored_info(self, source_id: str) -> dict | None:
        path = self._index_file(source_id)
        if not path.exists():
            return None
        with self._read_lock:
            try:
                db = _open_read_only(path)
                try:
                    row = db.execute("SELECT value FROM meta WHERE key = 'info'").fetchone()
                finally:
                    db.close()
            except sqlite3.Error:
                log.warning("unreadable media index %s", path)
                return None
        if row is None:
            return None
        info = json.loads(row[0])
        return info if info.get("version") == FORMAT_VERSION else None

    def indexed_ids(self) -> list[str]:
        try:
            names = os.listdir(self.base)
        except OSError:
            return []
        return sorted(n for n in names if SOURCE_ID.match(n) and (self.base / n / INDEX_FILE).exists())

    def sources(self) -> list[dict]:
        live = {s.id: s for s in self.provider.sources()}
        running = self.indexing
        result = []
        for source_id in list(live) + [i for i in self.indexed_ids() if i not in live]:
            info = self._stored_info(source_id)
            if source_id in live:
                item = live[source_id].describe()
            elif info is not None:
                if info["source"].get("path") and not path_allowed(info["source"]["path"]):
                    continue  # a network folder the user removed from the list: its index stayed
                item = dict(info["source"], connected=False, allowed=True, total=None, free=None)
            else:
                continue
            item["index"] = None if info is None else {
                k: info.get(k) for k in ("created_at", "duration", "folders", "files", "bytes", "errors")
            }
            item["indexing"] = source_id == running
            result.append(item)
        return result

    def add_folder(self, path: str) -> dict:
        source = self.provider.add_folder(path)
        item = source.describe()
        item["index"] = None
        info = self._stored_info(source.id)
        if info is not None:
            item["index"] = {k: info.get(k) for k in ("created_at", "duration", "folders", "files", "bytes", "errors")}
        item["indexing"] = False
        return item

    def remove_folder(self, source_id: str) -> None:
        """Forget an added folder and its index (data folder only, never the source).

        Of a folder that is not allowed (network path) only the entry in ``sources.json`` goes.
        """
        index_file = self._index_file(source_id)  # validates the id
        source = next((f for f in self.provider.folders() if f.id == source_id), None)
        if source is None:
            if index_file.exists() or any(s.id == source_id for s in self.provider.sources()):
                raise ValueError("only added folders can be removed")
            raise UnknownSourceError(source_id)
        with self._lock:
            build = self.build
            if build is not None and not build.finished and build.description["id"] == source_id:
                raise MediaIndexBusyError()
            self.provider.remove_folder(source_id)
            if not source.allowed:
                return
            folder = self.base / source_id
            with self._read_lock:
                shutil.rmtree(folder, ignore_errors=True)  # <data dir>/media/<id> only

    # -- runs
    def start(self, source_id: str) -> MediaIndexBuild:
        with self._lock:
            if self.build is not None and not self.build.finished:
                raise MediaIndexBusyError()
            source = next((s for s in self.provider.sources() if s.id == source_id), None)
            if source is None:
                if SOURCE_ID.match(source_id) and self._index_file(source_id).exists():
                    raise SourceDisconnectedError(source_id)
                raise UnknownSourceError(source_id)
            if not source.connected:
                raise SourceDisconnectedError(source_id)
            target = self.base / source_id / (INDEX_FILE + ".new")
            build = MediaIndexBuild(source, target)
            self.build = build
        threading.Thread(target=self._run, args=(build,), daemon=True, name="sizeseeker-media-index").start()
        return build

    def _run(self, build: MediaIndexBuild) -> None:
        build.run()
        with self._lock:
            try:
                if build.state != "done":
                    try:
                        os.remove(build.target)  # our own unfinished file in the data dir
                    except FileNotFoundError:  # the run did not get as far as creating it
                        pass
                    except OSError as exc:  # it never counts as an index, and the next run removes it first
                        log.warning("unfinished media index %s not removed: %s", build.target, exc)
                    return
                with self._read_lock:
                    os.replace(build.target, build.target.with_name(INDEX_FILE))  # data dir only
            finally:
                build.settled = True
        hook = self.on_indexed
        if hook is not None:
            try:
                hook(build.description["id"])
            except Exception:  # noqa: BLE001 - previews must not break indexing
                log.exception("media index hook failed")

    def cancel(self) -> bool:
        build = self.build
        if build is None or build.finished:
            return False
        build.cancel()
        return True

    def status(self) -> dict:
        build = self.build
        return {"build": build.status() if build else None}

    def wait(self, timeout: float = 60) -> None:
        """Until the current run has finished and its file is in place, or removed if it failed (tests)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            build = self.build
            if build is None:
                return
            if build.finished:
                with self._lock:  # the swap or removal happens under this lock
                    if build.settled:  # not just the state: the removal comes after it
                        return
            time.sleep(0.02)

    # -- reading
    def folder(self, source_id: str, path: str, sort: str = "auto") -> dict:
        path = clean_path(path)
        index_file = self._index_file(source_id)
        if not index_file.exists():
            if any(s.id == source_id for s in self.provider.sources()):
                raise NotIndexedError(source_id)
            raise UnknownSourceError(source_id)
        with self._read_lock:
            db = _open_read_only(index_file)
            try:
                info = json.loads(db.execute("SELECT value FROM meta WHERE key = 'info'").fetchone()[0])
                row = db.execute("SELECT id, parent, name, scheme, media, bytes, total_media, total_bytes"
                                 " FROM folders WHERE path = ?", (path,)).fetchone()
                if row is None:
                    raise FolderNotFoundError(path)
                folder_id = row[0]
                subfolders = [
                    {"name": r[0], "path": r[1], "media": r[2], "bytes": r[3], "total_media": r[4],
                     "total_bytes": r[5]}
                    for r in db.execute("SELECT name, path, media, bytes, total_media, total_bytes FROM folders"
                                        " WHERE parent = ?", (folder_id,))
                ]
                files = [
                    {"name": r[0], "size": r[1], "mtime": r[2], "kind": r[3], "thm": r[4], "lrv": r[5]}
                    for r in db.execute("SELECT name, size, mtime, kind, thm, lrv FROM files WHERE folder = ?",
                                        (folder_id,))
                ]
            finally:
                db.close()
        sorted_ = sort_entries(files, sort)
        flags = date_unreliable(sorted_["entries"], sorted_["scheme"])
        for entry, unreliable in zip(sorted_["entries"], flags):
            entry["date_unreliable"] = unreliable
        subfolders.sort(key=lambda f: f["name"].casefold())
        if sort == "size":  # largest first by the photos and videos in them; ties stay by name
            subfolders.sort(key=lambda f: f["total_bytes"], reverse=True)
        parent = path.rpartition("/")[0] if path else None
        return {
            "source": source_id,
            "path": path,
            "name": row[2] or info["source"]["name"],
            "parent": parent,
            "media": row[4], "bytes": row[5], "total_media": row[6], "total_bytes": row[7],
            "folders": subfolders,
            "files": sorted_["entries"],
            "scheme": sorted_["scheme"],
            "sort": sorted_["mode"],
            "order": sorted_["order"],
            "chapters_split": sorted_["chapters_split"],
            "groups": sorted_["groups"],
            "index": {"created_at": info["created_at"]},
        }

    # -- single files (previews); paths are only ever resolved through the index
    _FILE_COLUMNS = ("name", "size", "mtime", "kind", "thm", "lrv", "object_id", "thm_object_id", "lrv_object_id")

    def _query(self, source_id: str, sql: str, args: tuple) -> list[tuple]:
        index_file = self._index_file(source_id)
        if not index_file.exists():
            if any(s.id == source_id for s in self.provider.sources()):
                raise NotIndexedError(source_id)
            raise UnknownSourceError(source_id)
        with self._read_lock:
            db = _open_read_only(index_file)
            try:
                return db.execute(sql, args).fetchall()
            finally:
                db.close()

    def file_entry(self, source_id: str, path: str) -> dict:
        """One indexed media file by its relative path ("folder/name").

        Raises InvalidPathError, UnknownSourceError, NotIndexedError and
        FolderNotFoundError (also for files that are not in the index).
        """
        path = clean_path(path)
        folder, _, name = path.rpartition("/")
        if not name:
            raise FolderNotFoundError(path)
        rows = self._query(
            source_id,
            "SELECT " + ", ".join("f." + c for c in self._FILE_COLUMNS) +
            " FROM files f JOIN folders d ON f.folder = d.id WHERE d.path = ? AND f.name = ? ORDER BY f.id LIMIT 1",
            (folder, name),
        )
        if not rows:
            raise FolderNotFoundError(path)
        return dict(zip(self._FILE_COLUMNS, rows[0]), path=path)

    def first_file(self, source_id: str, folder: str, wanted: Callable[[str, int, float | None], bool]) -> None:
        """Calls ``wanted(path, size, mtime)`` for the media below ``folder`` until it returns True.

        The folder's own files come first. Reads the index and nothing else: unlike the other
        methods it does not even ask which sources are there. FolderNotFoundError if the folder
        (or the source) is not indexed.
        """
        folder = clean_path(folder)
        index_file = self._index_file(source_id)
        if not index_file.exists():
            raise FolderNotFoundError(folder)
        with self._read_lock:
            db = _open_read_only(index_file)
            try:
                row = db.execute("SELECT id FROM folders WHERE path = ?", (folder,)).fetchone()
                if row is None:
                    raise FolderNotFoundError(folder)
                # rows are fetched one by one, in the order of two database indexes: nothing to sort
                below = (folder + "/", folder + "0") if folder else ("", "\U0010ffff")  # "0" follows "/"
                for sql, args in (
                    ("SELECT ?, name, size, mtime FROM files WHERE folder = ? ORDER BY id", (folder, row[0])),
                    ("SELECT d.path, f.name, f.size, f.mtime FROM folders d CROSS JOIN files f ON f.folder = d.id"
                     " WHERE d.path > ? AND d.path < ? ORDER BY d.path, f.id", below),
                ):
                    for path, name, size, mtime in db.execute(sql, args):
                        if wanted(f"{path}/{name}" if path else name, size, mtime):
                            return
            finally:
                db.close()

    def index_stamp(self, source_id: str) -> tuple[int, int] | None:
        """Changes whenever the source is indexed again; None without an index."""
        try:
            st = self._index_file(source_id).stat()
        except (OSError, UnknownSourceError):
            return None
        return st.st_mtime_ns, st.st_size

    def indexed_type(self, source_id: str) -> str | None:
        """"local" or "mtp" as the index says, without looking for the source."""
        info = self._stored_info(source_id)
        return info["source"].get("type") if info is not None else None

    def local_index_roots(self) -> list[tuple[str, str]]:
        """(source id, absolute path) of the indexed drives and folders, as they were when indexed."""
        roots = []
        for source_id in self.indexed_ids():
            info = self._stored_info(source_id)
            if info is not None and info["source"].get("type") == "local" and info["source"].get("path"):
                roots.append((source_id, info["source"]["path"]))
        return roots

    def media_files(self, source_id: str) -> list[dict]:
        """All indexed media files of a source in folder order (as walked), then by name."""
        rows = self._query(
            source_id,
            "SELECT d.path, " + ", ".join("f." + c for c in self._FILE_COLUMNS) +
            " FROM files f JOIN folders d ON f.folder = d.id ORDER BY d.id, f.name",
            (),
        )
        return [dict(zip(self._FILE_COLUMNS, r[1:]), path=f"{r[0]}/{r[1]}" if r[0] else r[1]) for r in rows]


def clean_path(path: str) -> str:
    """A relative, "/"-separated index path; anything else raises InvalidPathError."""
    if len(path) > MAX_PATH_LENGTH or "\x00" in path:
        raise InvalidPathError(path)
    path = path.replace("\\", "/")
    if path.startswith("/"):  # absolute or UNC
        raise InvalidPathError(path)
    path = path.rstrip("/")
    if not path:
        return ""
    parts = path.split("/")
    if ":" in parts[0] or any(p in ("", ".", "..") for p in parts):
        raise InvalidPathError(path)
    return path


def _open_read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
