"""The plan of the media area: collected files and the target folder of each.

Nothing here copies, moves, creates, renames or deletes media or target
folders - the plan is only remembered. The one file written is
``<data dir>/media/plan.json`` (plus its temp file next to it).
When :mod:`media_transfer` renames a target folder, the plan follows
(:meth:`PlanStore.follow_rename`).

:class:`TargetBrowser` lists target folders read-only. Preview tiles of the
files found there are handed out by random, short-lived tokens, so that no
request can ever name a path of its own choice.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path

from .media_index import (
    SOURCE_ID,
    InvalidPathError,
    MediaIndexManager,
    NotIndexedError,
    UnknownSourceError,
    clean_path,
)
from .media_names import date_unreliable, media_kind, natural_key, sort_entries
from .media_preview import NotCachedError
from .media_sources import FILE_ATTRIBUTE_HIDDEN, SKIPPED_DRIVE_TYPES, drive_type, is_system_dir
from .scanner import normalize_path
from .system import PathError, check_path, one_line, user_folders, volume_label

log = logging.getLogger(__name__)

FORMAT_VERSION = 1
MAX_ENTRIES = 10_000
MAX_BODY = 8 * 1024 * 1024     # bytes of a PUT request
MAX_NAME_LENGTH = 300          # display name of a source
MAX_TARGET_LENGTH = 4096
MAX_SIZE = 2**53 - 1           # largest integer JavaScript keeps exact
TOKEN_TTL = 30 * 60            # seconds a preview token is valid
MAX_TOKENS = 20_000            # all tokens together, the oldest go first
MAX_FILES = 5_000              # media files listed per target folder
SUMMARY_SECONDS = 1.5          # a summary counts no longer than this ...
SUMMARY_ENTRIES = 20_000       # ... and no more files and folders than this
PHONES = "CrossDevice"         # in the folder of the user, see on_phone()

REQUIRED = {"source", "path", "name", "size", "kind", "source_name"}
OPTIONAL = {"added_at", "target"}
_WINDOWS_FORBIDDEN = re.compile(r'[\x00-\x1f<>:"/|?*]')


class PlanError(ValueError):
    """The plan or a target folder was refused; ``code`` is for the API."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


# ---------------------------------------------------------------- target folders
def check_target_format(path) -> str:
    """An absolute, normalised path on a drive letter. Never touches the disk.

    Network and device paths are refused here already, see :func:`system.check_path`.
    """
    if isinstance(path, str) and len(path) <= MAX_TARGET_LENGTH and _encodable(path) and _on_drive(path):
        forbidden = _WINDOWS_FORBIDDEN.search(path[3:]) if os.name == "nt" else "\x00" in path
        if not forbidden and normalize_path(path) == path:
            return path
    raise PlanError("invalid_target", "Target folders must be absolute local paths")


def _on_drive(path: str) -> bool:
    try:
        check_path(path)
    except PathError:
        return False
    return True


def check_local_drive(path: str) -> None:
    """Refuses network and optical drives, also behind a link."""
    if drive_type(path) in SKIPPED_DRIVE_TYPES:
        raise PlanError("not_local", "Only folders on local drives")
    if not _on_drive(os.path.realpath(path)):
        raise PlanError("not_local", "Only folders on local drives")


def on_phone(path: str) -> bool:
    """Is ``path`` the folder in which Windows 11 shows the files of phones, or in it, however it is spelled or linked?

    It looks like any folder of the PC, but what is there is on the phone: a file found there is no copy of
    the one on the phone, it is that one. Lists nothing. For paths that passed check_local_drive().
    """
    ways = {path, *(_resolved(str(p)) for p in (Path(path), *Path(path).parents))}  # a link may lead out again
    folders = {os.path.join(_resolved(folder), PHONES) for folder in user_folders()}
    if not folders:  # nobody knows where it is: the name has to do
        return any(os.path.normcase(PHONES) in os.path.normcase(way).split(os.sep) for way in ways)
    folders |= {_resolved(folder) for folder in folders}
    return any(path_below(way, folder) is not None for way in ways for folder in folders)


def _resolved(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def check_pc_folder(path: str) -> None:
    """For everything that is written to or deleted from: a local drive, and not a phone that looks like one."""
    check_local_drive(path)
    if on_phone(path):
        raise PlanError("on_phone", "This is on a phone, only folders of the PC are possible")


def _encodable(text: str) -> bool:
    """False for lone surrogates, which no JSON answer can carry."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def path_below(path: str, folder: str) -> list[str] | None:
    """The names that lead from ``folder`` to ``path`` ([]: it is the folder itself), None if it is somewhere
    else. Only whole names count (``Foto`` is not above ``Fotos``), on Windows without regard to case."""
    names, above = ([name for name in p.split(os.sep) if name] for p in (path, folder))
    same = [os.path.normcase(n) for n in names[:len(above)]] == [os.path.normcase(n) for n in above]
    return names[len(above):] if same else None


# ---------------------------------------------------------------- validation
def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _check_entry(raw, now: float) -> dict:
    if not isinstance(raw, dict) or not REQUIRED <= raw.keys() <= REQUIRED | OPTIONAL:
        raise PlanError("invalid_plan", "Every entry needs exactly the known fields")
    source, path = raw["source"], raw["path"]
    if not isinstance(source, str) or not SOURCE_ID.fullmatch(source):
        raise PlanError("invalid_source", "Not a source id")
    try:
        # index paths are stored with "/": anything clean_path() would change is not one
        if not isinstance(path, str) or not path or not _encodable(path) or clean_path(path) != path:
            raise InvalidPathError(path)
    except InvalidPathError:
        raise PlanError("invalid_path", "Path must be relative to the source") from None
    if raw["name"] != path.rpartition("/")[2]:
        raise PlanError("invalid_plan", "Name does not belong to the path")
    size, kind, source_name = raw["size"], raw["kind"], raw["source_name"]
    if not isinstance(size, int) or isinstance(size, bool) or not 0 <= size <= MAX_SIZE:
        raise PlanError("invalid_plan", "Invalid size")
    if kind not in ("image", "video"):
        raise PlanError("invalid_plan", "Invalid kind")
    if not isinstance(source_name, str) or len(source_name) > MAX_NAME_LENGTH or not _encodable(source_name):
        raise PlanError("invalid_plan", "Invalid source name")
    added_at = raw.get("added_at")
    if added_at is None:
        added_at = now
    elif not _number(added_at) or not 0 <= added_at <= MAX_SIZE:
        raise PlanError("invalid_plan", "Invalid date")
    target = raw.get("target")
    return {"source": source, "path": path, "name": raw["name"], "size": size, "kind": kind,
            "source_name": source_name, "added_at": added_at,
            "target": None if target is None else check_target_format(target)}


def check_plan(data) -> list[dict]:
    """The entries of a plan document, or PlanError. Looks at the format only, not at the disk."""
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list) or data.keys() - {"entries", "version"}:
        raise PlanError("invalid_plan", "The plan must be an object with a list of entries")
    if data.get("version", FORMAT_VERSION) != FORMAT_VERSION:
        raise PlanError("invalid_plan", "Unknown version of the plan")
    if len(data["entries"]) > MAX_ENTRIES:
        raise PlanError("too_many_entries", f"At most {MAX_ENTRIES} files", 413)
    now = time.time()
    entries = [_check_entry(raw, now) for raw in data["entries"]]
    if len({(e["source"], e["path"]) for e in entries}) != len(entries):
        raise PlanError("invalid_plan", "The same file twice")
    return entries


def parse_plan(body: bytes | str) -> list[dict]:
    def refuse(constant):
        raise ValueError(constant)  # NaN, Infinity

    try:
        data = json.loads(body, parse_constant=refuse)
    except (ValueError, RecursionError):
        raise PlanError("invalid_plan", "Not a JSON document") from None
    return check_plan(data)


# ---------------------------------------------------------------- store
class PlanStore:
    """``<data dir>/media/plan.json``, kept in memory and replaced as a whole."""

    def __init__(self, media: MediaIndexManager) -> None:
        self.media = media
        self.path = media.base / "plan.json"
        self._lock = threading.Lock()
        self._broken = False
        self._entries: list[dict] = []
        try:
            self._entries = parse_plan(self.path.read_bytes())
        except FileNotFoundError:
            pass
        except (OSError, PlanError) as exc:
            log.warning("ignoring unreadable plan %s (%s)", self.path, exc)
            self._broken = True

    def entries(self) -> list[dict]:
        with self._lock:
            return [dict(e) for e in self._entries]

    def replace(self, body: bytes) -> int:
        """Validate and store a whole plan; the number of entries.

        Target folders that are new in the plan must exist and not be on a phone.
        Those stored before may be missing: otherwise an unplugged target drive would
        block every other change of the basket. :mod:`media_transfer` checks all again.
        """
        entries = parse_plan(body)
        with self._lock:
            known = {e["target"] for e in self._entries}
            for target in {e["target"] for e in entries} - known - {None}:
                check_pc_folder(target)
                if not os.path.isdir(target):
                    raise PlanError("target_not_found", f"Target folder not found: {target}", 404)
            self._write(entries)
            self._entries = entries
        return len(entries)

    def follow_rename(self, old: str, new: str, rename) -> int:
        """Renames a folder and takes the target folders at or below ``old`` along; the number of entries.

        ``rename(old, new)`` does it on the disk (see :mod:`media_transfer`), and nobody can read or replace
        the plan meanwhile. If the plan cannot be stored, the folder gets its old name back.
        """
        with self._lock:
            real = os.path.realpath(old)
            moved = {}  # target -> what it is called afterwards
            for target in {e["target"] for e in self._entries} - {None}:
                rest = path_below(target, old)
                if rest is None:  # spelled in another way, e.g. behind a link?
                    rest = path_below(os.path.realpath(target), real)
                if rest is not None:
                    moved[target] = os.path.join(new, *rest)
            for target in moved.values():
                check_target_format(target)  # or the stored plan could not be read any more
            count = sum(e["target"] in moved for e in self._entries)
            entries = [{**e, "target": moved.get(e["target"], e["target"])} for e in self._entries]
            rename(old, new)
            if entries != self._entries:
                try:
                    self._write(entries)
                except Exception:
                    log.exception("could not write the plan, the folder gets its old name back")
                    try:
                        rename(new, old)
                    except OSError:
                        log.exception("%s could not be called %s again", one_line(new), one_line(old))
                        self._entries = entries  # what is true on the disk; stored with the next change
                        raise PlanError("renamed_not_saved", "The folder was renamed, but the plan could not be "
                                        "written to the data folder", 500) from None
                    raise PlanError("plan_not_saved", "The plan could not be written to the data folder, "
                                    "the folder kept its name", 500) from None
                self._entries = entries
        return count

    def _write(self, entries: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)  # <data dir>/media only
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": FORMAT_VERSION, "entries": entries}, indent=1), encoding="utf-8")
        if self._broken:
            # The unreadable plan would be overwritten now. It may hold work that can be
            # rescued by hand, so it stays next to the new one under another name.
            try:
                os.replace(self.path, self.path.with_name(f"plan.broken-{time.time_ns()}.json"))  # <data dir>/media only
            except FileNotFoundError:
                pass
            self._broken = False
        os.replace(tmp, self.path)  # <data dir>/media/plan.tmp -> plan.json

    def describe(self) -> dict:
        """The plan with the current state of every file's source."""
        entries = self.entries()
        wanted = {e["source"] for e in entries}
        connected = {s.id for s in self.media.provider.sources() if s.connected} if wanted else set()
        indexed = {source: self._indexed(source) for source in wanted}
        for e in entries:
            e["connected"] = e["source"] in connected
            e["indexed"] = e["path"] in indexed[e["source"]]
        return {"entries": entries, "max_entries": MAX_ENTRIES}

    def _indexed(self, source_id: str) -> set[str]:
        try:
            return {f["path"] for f in self.media.media_files(source_id)}
        except (UnknownSourceError, NotIndexedError):
            return set()
        except sqlite3.Error:
            log.warning("unreadable media index of %s", source_id)
            return set()


# ---------------------------------------------------------------- browsing target folders
@dataclass(frozen=True)
class TargetFile:
    path: str
    size: int
    mtime_ns: int
    expires: float
    cover: str | None = None  # cache key: this tile from the cache or none, the file is not looked at


class TargetBrowser:
    """Read-only listings of local folders, with preview tokens for their media files."""

    def __init__(self, previews, clock=time.monotonic) -> None:
        self.previews = previews
        self._clock = clock
        self._lock = threading.Lock()
        self._tokens: OrderedDict[str, TargetFile] = OrderedDict()  # oldest first = expires first

    # -- tokens
    def _issue(self, found: list[tuple[str, int, int]], cover: str | None = None) -> list[str]:
        expires = self._clock() + TOKEN_TTL
        tokens = []
        with self._lock:
            for path, size, mtime_ns in found:
                token = secrets.token_urlsafe(24)
                self._tokens[token] = TargetFile(path, size, mtime_ns, expires, cover)
                tokens.append(token)
            self._drop_old()
        return tokens

    def _drop_old(self) -> None:
        now = self._clock()
        while self._tokens:
            first = next(iter(self._tokens))
            if len(self._tokens) <= MAX_TOKENS and self._tokens[first].expires > now:
                return
            del self._tokens[first]

    def thumb(self, token: str) -> tuple[str, bytes]:
        """(cache key, JPEG) of the file a token was issued for, as long as it is unchanged."""
        with self._lock:
            self._drop_old()
            file = self._tokens.get(token)
        if file is None:
            raise PlanError("unknown_token", "Unknown or expired preview", 404)
        if file.cover is not None:
            data = self.previews.cache.get(file.cover)
            if data is None:
                raise NotCachedError("not_cached")
            return file.cover, data
        try:
            st = os.stat(file.path, follow_symlinks=False)
        except OSError:
            st = None
        if st is None or (st.st_size, st.st_mtime_ns) != (file.size, file.mtime_ns):
            raise PlanError("file_changed", "The file changed since the folder was listed", 404)
        return self.previews.target_thumb(file.path, media_kind(file.path), st)

    # -- listing
    def browse(self, path: str, checked_dir, files: bool = True) -> dict:
        """Subfolders and media files of ``path``; ``files=False``: subfolders only (folder tree).

        ``checked_dir`` is the common path check of the API (on a drive letter, exists, is a folder).
        """
        path = checked_dir(path)
        check_local_drive(path)
        folders, found = self._scan(path, files)
        folders.sort(key=lambda f: natural_key(f["name"]))
        parent = os.path.dirname(path)
        root = os.path.splitdrive(path)[0] + os.sep
        try:
            usage = shutil.disk_usage(path)
            total, free = usage.total, usage.free
        except OSError:
            total = free = None
        result = {
            "path": path,
            "name": os.path.basename(path) or path,
            "parent": parent if parent != path else None,
            "drive": {"path": root, "label": volume_label(root), "total": total, "free": free},
            "folders": folders,
        }
        if files:
            sorted_ = sort_entries(found, "auto")
            entries = sorted_["entries"]
            for entry, unreliable in zip(entries, date_unreliable(entries, sorted_["scheme"])):
                entry["date_unreliable"] = unreliable
            shown = [{k: e[k] for k in ("name", "size", "mtime", "kind", "date_unreliable")} for e in entries[:MAX_FILES]]
            stamps = {f["name"]: f["mtime_ns"] for f in found}
            tokens = self._issue([(os.path.join(path, f["name"]), f["size"], stamps[f["name"]]) for f in shown])
            self.previews.annotate_target(path, shown)
            for f, token in zip(shown, tokens):
                f["token"] = token
            result.update(files=shown, media=len(found), bytes=sum(f["size"] for f in found),
                          truncated=len(found) > len(shown), sort=sorted_["mode"], scheme=sorted_["scheme"])
        return result

    def summary(self, path: str, checked_dir) -> dict:
        """Media below ``path``, subfolders included: how many, how large, and a token for a picture.

        Counted live, as :meth:`browse` would list them, but only within SUMMARY_SECONDS and
        SUMMARY_ENTRIES: ``complete`` is False if there may be more (also because a subfolder
        could not be read). The picture (``cover``) is one the cache has already, or None.
        """
        path = checked_dir(path)
        check_local_drive(path)
        deadline = self._clock() + SUMMARY_SECONDS
        keys, has = self.previews.target_cover_keys(path), self.previews.cache.lookup()
        media = size = seen = 0
        complete, cover = True, None
        waiting = deque([path])
        while waiting:
            folder = waiting.popleft()
            try:
                for entry, kind, st in self._entries(folder):
                    seen += 1
                    if seen > SUMMARY_ENTRIES or self._clock() > deadline:
                        complete = False
                        waiting.clear()
                        break
                    if entry is None:
                        complete = False  # could not be read
                    elif kind == "dir":
                        waiting.append(entry.path)
                    elif kind is not None:
                        media += 1
                        size += st.st_size
                        if cover is None and (key := next(filter(has, keys(entry.path, st)), None)) is not None:
                            [cover] = self._issue([(entry.path, st.st_size, st.st_mtime_ns)], cover=key)
            except PlanError:
                if folder == path:
                    raise
                complete = False
        return {"path": path, "media": media, "bytes": size, "complete": complete, "cover": cover}

    @staticmethod
    def _entries(path: str, files: bool = True):
        """What target folders show of ``path``: (entry, kind, stat) with the kind "dir", "image", "video"
        or None (any other file). Hidden and system entries and links are left out; (None, None, None)
        stands for an entry that could not be read."""
        try:
            with os.scandir(path) as it:
                for entry in it:
                    try:
                        if entry.is_symlink() or entry.is_junction() or not _encodable(entry.name):
                            continue
                        st = entry.stat(follow_symlinks=False)
                        if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_HIDDEN:
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if is_system_dir(entry):
                                continue
                            kind = "dir"
                        else:
                            kind = media_kind(entry.name) if files else None
                            if kind is not None:
                                # not entry.stat(): its values can lag behind for hard links
                                st = os.stat(entry.path, follow_symlinks=False)
                        found = (entry, kind, st)
                    except OSError:
                        found = (None, None, None)
                    yield found
        except PermissionError:
            raise PlanError("access_denied", "Access denied", 403) from None
        except OSError:
            raise PlanError("read_error", "The folder could not be read", 500) from None

    @classmethod
    def _scan(cls, path: str, files: bool) -> tuple[list[dict], list[dict]]:
        folders, found = [], []
        for entry, kind, st in cls._entries(path, files):
            if kind == "dir":
                folders.append({"name": entry.name, "path": os.path.join(path, entry.name)})
            elif kind is not None:
                found.append({"name": entry.name, "size": st.st_size, "mtime": st.st_mtime,
                              "mtime_ns": st.st_mtime_ns, "kind": kind})
        return folders, found
