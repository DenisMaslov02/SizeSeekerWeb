"""Copying and checking. Only in tmp_path and with fake phones; no original may ever change."""

import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sizeseekerweb import media_transfer, wpd
from sizeseekerweb.app import create_app
from sizeseekerweb.media_index import MediaIndexManager
from sizeseekerweb.media_plan import PlanStore
from sizeseekerweb.media_preview import PreviewManager, Tools
from sizeseekerweb.media_sources import FileItem, FolderListing, PhoneFiles, volume_serial
from sizeseekerweb.media_transfer import (
    CHUNK,
    DEVICE_ERRORS,
    LogError,
    RunLog,
    TransferError,
    TransferManager,
    numbered,
    read_log,
    read_unbuffered,
    valid_name,
)

from .conftest import BASE_URL, PORT, WRITE_HEADERS, make_junction, stop_previews
from .test_media_index import MTIME, index_folder, phone_registry
from .test_media_phone import SHIFTS
from .test_media_preview import FakeDevice, FakePhone, jpeg_bytes, previews_for, put

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
CAMERA, OTHER = "Phone/DCIM/Camera", "Phone/DCIM/Other"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def content(name: str, size: int = 5000) -> bytes:
    return (name.encode() * (size // len(name) + 1))[:size]


class Phone(FakePhone):
    """``files``: path -> content; the object of "x/red.jpg" is called "red.jpg" in the tests.

    ``on_block(object, read, position)`` is called before every block, ``read`` counts the times
    the object was read. ``delivers[object, read]`` is what that read gives instead of the file.
    """

    def __init__(self, files: dict[str, bytes], mtime=MTIME):
        super().__init__([])
        self.files, self.mtimes = dict(files), dict.fromkeys(files, mtime)
        self.unplugged, self.on_block = False, None
        self.delivers, self.reads = {}, {}
        self.update()

    def update(self):
        folders: dict[str, list] = {}
        for path, data in self.files.items():
            folder, _, name = path.rpartition("/")
            folders.setdefault(folder, []).append(FileItem(name, len(data), self.mtimes[path], name))
            self.contents[name] = data
        self.listings = [FolderListing("", None, [])] + [
            FolderListing(folder, f"[{folder}]", items) for folder, items in folders.items()]

    @contextmanager
    def _opened(self):
        if self.unplugged:
            raise OSError("ERROR_DEVICE_NOT_CONNECTED")
        yield Device(self)
        if self.unplugged:
            raise OSError("closing an unplugged device fails too")


class Device(FakeDevice):
    def object(self, object_id):
        if self.phone.unplugged:
            raise OSError("unplugged")
        return super().object(object_id)

    def read(self, object_id, chunk=1024, limit=None):
        phone, name = self.phone, self.object(object_id)
        assert wpd.LOCK._is_owned()
        count = phone.reads[name] = phone.reads.get(name, 0) + 1
        phone.calls.append(("read", name))
        data = phone.delivers.get((name, count), phone.contents[name])
        for start in range(0, len(data), phone.chunk):
            if phone.on_block is not None:
                phone.on_block(name, count, start)
            self.object(object_id)  # still the same session?
            yield data[start:start + phone.chunk]


class World:
    """A data folder, originals in ``cam`` and ``phone``, and empty target folders."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.cam, self.target = tmp_path / "cam", tmp_path / "target"
        self.target.mkdir()
        self.phone = Phone({f"{CAMERA}/red.jpg": content("red"), f"{CAMERA}/green.jpg": content("green", 3000),
                            f"{CAMERA}/blue.mp4": content("blue", 9000), f"{OTHER}/red.jpg2.jpg": content("x", 10)})
        self.media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [self.phone]))
        self.previews = previews_for(self.media)
        self.transfers = TransferManager(self.media, PlanStore(self.media))
        self.parts_expected = False

    def index_phone(self) -> str:
        self.media.start(self.phone.id)
        self.media.wait()
        assert self.media.status()["build"]["state"] == "done"
        return self.phone.id

    def index_cam(self, **files) -> str:
        for name, data in files.items():
            path = put(self.cam / name.replace("__", "."), data)
            os.utime(path, (MTIME, MTIME))
        return index_folder(self.media, self.cam)

    def plan(self, *entries):
        """(source id, path[, target folder]) each"""
        known = {}
        rows = []
        for source, path, *target in entries:
            if source not in known:
                known[source] = {f["path"]: f for f in self.media.media_files(source)}
            row = known[source].get(path, {"size": 1, "kind": "image"})
            rows.append({"source": source, "path": path, "name": path.rpartition("/")[2], "size": row["size"],
                         "kind": row["kind"], "source_name": source,
                         "target": str(target[0] if target else self.target) if target != [None] else None})
        self.transfers.plan.replace(json.dumps({"entries": rows}).encode())

    def start(self, mode="copy"):
        return self.transfers.start(mode)

    def run(self, mode="copy"):
        run = self.start(mode)
        return self.finish(run)

    def finish(self, run):
        self.transfers.wait(30)
        assert run.finished, run.status()
        assert run.status()["current"] is None
        assert run.status()["files_done"] == len(run.files)
        return run

    def names(self, folder=None) -> dict[str, bytes]:
        return {p.name: p.read_bytes() if p.is_file() else None for p in (folder or self.target).iterdir()}

    def log(self, run) -> list[dict]:
        return read_log(self.transfers.folder / f"{run.id}.jsonl")

    def parts(self) -> list[Path]:
        return list(self.tmp.rglob(".ssw-*"))


@pytest.fixture
def s(tmp_path, monkeypatch):
    monkeypatch.setattr(media_transfer, "LOCK_PAUSES", (0.01,))
    monkeypatch.setattr(media_transfer, "OPEN_PAUSE", 0.01)
    world = World(tmp_path)
    yield world
    world.transfers.cancel(now=True)
    world.transfers.wait(30)
    world.previews.cancel()
    world.previews.wait()
    if not world.parts_expected:
        assert world.parts() == []


def results(run) -> list[tuple]:
    return [(f.status, f.reason) for f in run.files]


RED, GREEN, BLUE = f"{CAMERA}/red.jpg", f"{CAMERA}/green.jpg", f"{CAMERA}/blue.mp4"


# ---------------------------------------------------------------- names
def test_numbered_names():
    assert [numbered(n, 1) for n in ("a.tar.gz", ".nomedia", "foto", "foto (1).jpg", "IMG.JPG")] == [
        "a.tar (1).gz", ".nomedia (1)", "foto (1)", "foto (1) (1).jpg", "IMG (1).JPG"]
    assert numbered("a.jpg", 0) == "a.jpg" and numbered("a.jpg", 12) == "a (12).jpg"


def test_valid_names():
    for name in ("a.jpg", ".nomedia", "foto (1).jpg", "CONTACT.jpg", "COM.jpg", "COM10.jpg", "Über uns 😀.jpg", "a..b"):
        assert valid_name(name), name
    for name in ("", ".", "..", "a:b.jpg", "a.jpg:x", "a?.jpg", "a*.jpg", "a/b", "a\\b", 'a".jpg', "a|b", "<a>", "a\n.jpg",
                 "a.", "a ", "a.jpg.", "a.jpg ", "CON", "con.jpg", "CON .jpg", "nul.tar.gz", "AUX", "PRN.x", "COM1.jpg",
                 "lpt9.jpg", "COM¹.jpg", "CONIN$", "conout$.jpg"):
        assert not valid_name(name), name


# ---------------------------------------------------------------- reading back
@pytest.mark.parametrize("size", [0, 1, 4095, 4096, 4097, CHUNK - 1, CHUNK, CHUNK + 1, 2 * CHUNK])
def test_unbuffered_reading_gives_the_whole_file(tmp_path, size):
    data = os.urandom(size)
    path = put(tmp_path / "x", data)
    assert b"".join(bytes(b) for b in read_unbuffered(str(path))) == data


@windows_only
def test_copies_are_read_past_the_file_cache(s, monkeypatch):
    opened = []
    real = media_transfer._open_handle

    def open_handle(path, access, disposition, flags):
        opened.append((os.path.basename(path), bool(flags & 0x20000000)))
        return real(path, access, disposition, flags)

    monkeypatch.setattr(media_transfer, "_open_handle", open_handle)
    s.plan((s.index_phone(), RED))
    for _ in range(2):  # the copy, then the comparison with it
        s.run()
        assert opened[-1] == ("red.jpg", True)
        opened.clear()


# ---------------------------------------------------------------- copying
def test_copy_from_a_phone(s):
    phone = s.index_phone()
    s.plan((phone, RED), (phone, BLUE))
    run = s.run()
    assert run.state == "done" and results(run) == [("copied", None)] * 2
    assert s.names() == {"red.jpg": content("red"), "blue.mp4": content("blue", 9000)}
    assert all(p.stat().st_mtime == MTIME for p in s.target.iterdir())
    assert s.phone.reads == {"red.jpg": 1, "blue.mp4": 1}  # no second reading when copying
    red = run.files[0]
    assert red.h1 == red.h2 == sha(content("red")) and red.h3 is None
    assert red.copy == str(s.target / "red.jpg") and red.source_modified == MTIME
    assert red.copy_state[2:] == (5000, (s.target / "red.jpg").stat().st_mtime_ns)

    events = s.log(run)
    assert [e["event"] for e in events] == ["run", "part", "file", "part", "file", "end"]
    assert events[0]["run"] == run.id and events[0]["mode"] == "copy" and all(e["time"] for e in events)
    assert events[1]["part"] == str(s.target / f".ssw-{run.id}-1.part")
    entry = events[2]
    assert (entry["status"], entry["source"], entry["path"], entry["copy"], entry["size"]) == (
        "copied", phone, RED, red.copy, 5000)
    assert entry["h1"] == entry["h2"] == red.h1 and entry["deletable"] is False
    assert events[-1]["state"] == "done" and events[-1]["counts"]["copied"] == 2


def test_copy_from_a_drive(s):
    cam = s.index_cam(a__jpg=b"a" * 100, empty__jpg=b"", big__mp4=os.urandom(CHUNK + 5))
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in s.cam.iterdir()}
    s.plan((cam, "a.jpg"), (cam, "empty.jpg"), (cam, "big.mp4"))
    run = s.run("move")
    assert results(run) == [("copied", None)] * 3
    assert s.names() == s.names(s.cam) and all(p.stat().st_mtime == MTIME for p in s.target.iterdir())
    assert all(f.deletable and f.h1 == f.h2 and f.h3 is None for f in run.files)
    red = run.files[0]
    assert red.source_path == str(s.cam / "a.jpg") and red.source_mtime_ns == before[s.cam / "a.jpg"][1]
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in s.cam.iterdir()} == before


def test_moving_from_a_phone_reads_twice_and_deletes_nothing(s):
    phone = s.index_phone()
    s.plan((phone, RED), (phone, GREEN))
    run = s.run("move")
    assert results(run) == [("copied", None)] * 2
    assert all(f.deletable and f.h1 == f.h2 == f.h3 for f in run.files)
    assert s.phone.reads == {"red.jpg": 2, "green.jpg": 2}
    assert run.status()["deletable"] == {"files": 2, "bytes": 8000, "sources": [
        {"source": phone, "name": "Fake Phone", "type": "mtp", "files": 2, "bytes": 8000}]}


def test_nothing_is_deletable_when_copying(s):
    phone, cam = s.index_phone(), s.index_cam(a__jpg=b"a")
    s.plan((phone, RED), (cam, "a.jpg"))
    for status in ("copied", "already_saved"):
        run = s.run("copy")
        assert results(run) == [(status, None)] * 2
        assert not any(f.deletable for f in run.files) and run.status()["deletable"]["files"] == 0
        assert not any(e.get("deletable") for e in s.log(run))


# ---------------------------------------------------------------- names that are taken
@pytest.mark.parametrize("mode", ["copy", "move"])
def test_a_repetition_copies_nothing(s, monkeypatch, mode):
    phone, cam = s.index_phone(), s.index_cam(a__jpg=b"a" * 100)
    put(s.target / "red.jpg", b"R" * 5000)  # same size, other content: the copy is "red (1).jpg"
    s.plan((phone, RED), (cam, "a.jpg"))
    assert results(s.run()) == [("copied", None)] * 2
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ctime_ns) for p in s.target.iterdir()}
    assert sorted(before) == ["a.jpg", "red (1).jpg", "red.jpg"]
    monkeypatch.setattr(media_transfer, "_free", lambda folder: 0)  # no space is needed either
    monkeypatch.setattr(media_transfer.shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(1, 1, 0))
    assert s.transfers.check()["drives"][0]["needed"] == 0
    run = s.run(mode)
    assert results(run) == [("already_saved", None)] * 2
    assert [f.copy for f in run.files] == [str(s.target / "red (1).jpg"), str(s.target / "a.jpg")]
    assert [f.deletable for f in run.files] == [mode == "move"] * 2
    assert (run.files[0].h3 is not None) == (mode == "move")  # read again before it may be deleted
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ctime_ns) for p in s.target.iterdir()} == before
    assert "part" not in [e["event"] for e in s.log(run)]


def test_same_name_with_another_content(s):
    phone = s.index_phone()
    put(s.target / "RED.jpg", b"precious")
    (s.target / "red (1).jpg").mkdir()  # a folder takes the name as well
    put(s.target / "red (2).jpg", b"R" * 5000)
    s.plan((phone, RED))
    run = s.run("move")
    assert results(run) == [("copied", None)] and run.files[0].deletable
    assert s.names() == {"RED.jpg": b"precious", "red (1).jpg": None, "red (2).jpg": b"R" * 5000,
                         "red (3).jpg": content("red")}


def test_a_name_taken_between_writing_and_renaming(s, monkeypatch):
    real = media_transfer._rename_new
    tried = []

    def rename(old, new):
        if len(tried) < 2:
            put(Path(new), b"faster %d" % len(tried))
        tried.append(os.path.basename(new))
        real(old, new)

    monkeypatch.setattr(media_transfer, "_rename_new", rename)
    s.plan((s.index_phone(), RED))
    assert results(s.run()) == [("copied", None)]
    assert tried == ["red.jpg", "red (1).jpg", "red (2).jpg"]
    assert s.names() == {"red.jpg": b"faster 0", "red (1).jpg": b"faster 1", "red (2).jpg": content("red")}


def test_same_names_and_the_same_file_twice_in_one_run(s):
    put(s.cam / "a" / "x.jpg", b"first")
    put(s.cam / "b" / "x.jpg", b"other")
    put(s.cam / "c" / "x.jpg", b"first")
    whole, part = index_folder(s.media, s.cam), index_folder(s.media, s.cam / "a")
    s.plan((whole, "a/x.jpg"), (whole, "b/x.jpg"), (whole, "c/x.jpg"), (part, "x.jpg"))
    run = s.run("move")
    assert results(run) == [("copied", None), ("copied", None), ("already_saved", None), ("already_saved", None)]
    assert s.names() == {"x.jpg": b"first", "x (1).jpg": b"other"}
    assert [os.path.basename(f.copy) for f in run.files] == ["x.jpg", "x (1).jpg", "x.jpg", "x.jpg"]


def test_a_locked_file_in_the_target_folder_is_not_taken_for_the_copy(s, monkeypatch):
    def blocked(path):
        if os.path.basename(path) == "red.jpg":
            raise PermissionError(errno.EACCES, "in use")
        return real(path)

    real = media_transfer.read_unbuffered
    put(s.target / "red.jpg", content("red"))
    monkeypatch.setattr(media_transfer, "read_unbuffered", blocked)
    s.plan((s.index_phone(), RED))
    assert results(s.run()) == [("copied", None)] and sorted(s.names()) == ["red (1).jpg", "red.jpg"]


# ---------------------------------------------------------------- the original itself
def nothing_happens(s, source, path, target):
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in s.tmp.rglob("*.jpg")}
    s.plan((source, path, target))
    for mode in ("copy", "move"):
        run = s.run(mode)
        assert results(run) == [("skipped", "same_file")]
        assert run.files[0].deletable is False and run.files[0].copy is None
        assert run.status()["deletable"]["files"] == 0
    assert {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in s.tmp.rglob("*.jpg")} == before


def test_the_target_is_the_folder_of_the_original(s):
    nothing_happens(s, s.index_cam(a__jpg=b"only one"), "a.jpg", s.cam)


@pytest.mark.parametrize("name", ["a.jpg", "a (1).jpg"])
def test_a_hard_link_is_no_copy(s, name):
    cam = s.index_cam(a__jpg=b"only one")
    if name != "a.jpg":
        put(s.target / "a.jpg", b"only_one")
    os.link(s.cam / "a.jpg", s.target / name)
    nothing_happens(s, cam, "a.jpg", s.target)


def test_the_folder_of_the_original_behind_a_junction(s):
    cam = s.index_cam(a__jpg=b"only one")
    link = s.tmp / "link"
    if not make_junction(link, s.cam):
        pytest.skip("no junctions here")
    try:
        nothing_happens(s, cam, "a.jpg", link)
    finally:
        os.rmdir(link) if os.name == "nt" else os.unlink(link)


# ---------------------------------------------------------------- wrong copies
def damage(monkeypatch, change):
    """``change(path)`` right after a copy got its name."""
    real = media_transfer._rename_new

    def rename(old, new):
        real(old, new)
        change(Path(new))

    monkeypatch.setattr(media_transfer, "_rename_new", rename)


def test_a_damaged_copy_is_removed(s, monkeypatch):
    def flip(path):
        st = path.stat()
        with open(path, "r+b") as f:
            f.seek(2000)
            f.write(b"\0")
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))  # only the disk knows

    damage(monkeypatch, flip)
    phone, cam = s.index_phone(), s.index_cam(a__jpg=b"a" * 4000)
    s.plan((phone, RED), (cam, "a.jpg"))
    run = s.run("move")
    assert results(run) == [("failed", "mismatch")] * 2
    assert s.names() == {} and (s.cam / "a.jpg").read_bytes() == b"a" * 4000
    red = run.files[0]
    assert red.h1 == sha(content("red")) != red.h2 and (red.copy, red.leftover, red.deletable) == (None, None, False)
    assert s.phone.reads == {"red.jpg": 1}


@pytest.mark.parametrize("when", ["before", "while"])
def test_a_copy_somebody_else_wrote_to_is_not_removed(s, monkeypatch, when):
    def edit(path):
        path.write_bytes(b"edited by another program")

    if when == "before":
        real = media_transfer.read_unbuffered
        monkeypatch.setattr(media_transfer, "read_unbuffered", lambda path: edit(Path(path)) or real(path))
    else:
        def blocks(path):
            yield from real(path)
            edit(Path(path))

        real = media_transfer.read_unbuffered
        monkeypatch.setattr(media_transfer, "read_unbuffered", blocks)
    s.plan((s.index_phone(), RED))
    run = s.run("move")
    assert results(run) == [("failed", "copy_changed")] and not run.files[0].deletable
    assert s.names() == {"red.jpg": b"edited by another program"}
    assert run.files[0].leftover == str(s.target / "red.jpg") == s.log(run)[-2]["leftover"]


@pytest.mark.parametrize("same", ["nothing", "size and date"])
def test_a_file_that_took_the_place_of_the_copy_is_not_removed(s, monkeypatch, same):
    """Right after the copy got its name, before anybody looked at it."""
    foreign = b"foreign, the only one" if same == "nothing" else b"F" * 5000

    def swap(path):
        os.rename(path, s.tmp / "moved.jpg")
        put(path, foreign)
        if same != "nothing":
            os.utime(path, (MTIME, MTIME))

    damage(monkeypatch, swap)
    s.plan((s.index_phone(), RED))
    run = s.run("move")
    assert results(run) == [("failed", "copy_changed")] and not run.files[0].deletable and run.files[0].copy is None
    assert s.names() == {"red.jpg": foreign} and run.files[0].leftover == str(s.target / "red.jpg")


def test_a_copy_with_another_file_id_after_renaming(s, monkeypatch):
    """Which is what FAT does to a file that gets a longer name: the content decides."""
    def swap(path):
        os.rename(path, s.tmp / "moved.jpg")
        put(path, content("red"))
        os.utime(path, (MTIME, MTIME))

    damage(monkeypatch, swap)
    s.plan((s.index_phone(), RED))
    run = s.run("move")
    assert results(run) == [("copied", None)] and run.files[0].deletable and s.names() == {"red.jpg": content("red")}
    assert run.files[0].copy_state == media_transfer._state(os.lstat(s.target / "red.jpg"))


def test_a_copy_somebody_touched_right_after_renaming(s, monkeypatch):
    """The content is still right, but it is not the file any more that was written."""
    damage(monkeypatch, lambda path: os.utime(path, (MTIME + 60, MTIME + 60)))
    s.plan((s.index_phone(), RED))
    run = s.run("move")
    assert results(run) == [("failed", "copy_changed")] and not run.files[0].deletable
    assert s.names() == {"red.jpg": content("red")} and run.files[0].leftover == str(s.target / "red.jpg")


def test_only_plain_files_are_removed(tmp_path):
    """os.remove() would remove a junction."""
    (tmp_path / "folder").mkdir()
    if not make_junction(tmp_path / "x.part", tmp_path / "folder"):
        pytest.skip("no junctions here")
    assert media_transfer._remove_own(str(tmp_path / "x.part")) is False and os.path.lexists(tmp_path / "x.part")


@pytest.mark.parametrize("meanwhile", ["edited", "a folder", "nothing"])
def test_every_try_to_remove_the_copy_looks_at_it_again(s, monkeypatch, meanwhile):
    """Another program has it open at the first try, and may have written to it at the second."""
    copy, tries, real = s.target / "red.jpg", [], os.remove

    def remove(path):
        if str(path) != str(copy):
            return real(path)
        tries.append(path)
        if len(tries) == 1:
            if meanwhile == "edited":
                copy.write_bytes(b"edited by another program")
            elif meanwhile == "a folder":
                os.rename(copy, s.tmp / "moved.jpg")
                copy.mkdir()
            raise PermissionError(errno.EACCES, "in use")
        real(path)

    def broken(path):
        raise OSError(errno.EIO, "bad sector")
        yield

    monkeypatch.setattr(media_transfer, "read_unbuffered", broken)
    monkeypatch.setattr(media_transfer.os, "remove", remove)
    s.plan((s.index_phone(), RED))
    run = s.run()
    assert results(run) == [("failed", "verify_error")]
    if meanwhile == "nothing":
        assert s.names() == {} and len(tries) == 2 and run.files[0].leftover is None
    else:
        assert s.names() == {"red.jpg": b"edited by another program" if meanwhile == "edited" else None}
        assert len(tries) == 1 and run.files[0].leftover == str(copy)


def test_a_copy_that_cannot_be_read_back_is_removed(s, monkeypatch):
    def broken(path):
        raise OSError(errno.EIO, "bad sector")
        yield

    monkeypatch.setattr(media_transfer, "read_unbuffered", broken)
    s.plan((s.index_phone(), RED))
    assert results(s.run("move")) == [("failed", "verify_error")] and s.names() == {}


# ---------------------------------------------------------------- phones: the right file
@pytest.mark.parametrize("shift", SHIFTS[:6])
def test_outdated_object_ids(s, shift):
    phone = s.index_phone()
    s.phone.replug(shift)
    s.plan((phone, RED), (phone, GREEN), (phone, BLUE))
    run = s.run("move")
    assert results(run) == [("copied", None)] * 3 and all(f.deletable for f in run.files)
    assert s.names() == {"red.jpg": content("red"), "green.jpg": content("green", 3000), "blue.mp4": content("blue", 9000)}
    assert s.phone.listed.count(f"[{CAMERA}]") == 1


@pytest.mark.parametrize("when", ["first reading", "between", "second reading"])
def test_plugged_in_again_during_a_file(s, monkeypatch, when):
    """All ids belong to other objects from then on."""
    def on_block(name, count, position):
        reading = {1: "first reading", 2: "second reading"}.get(count)
        if name == "red.jpg" and reading == when and position == 2048 and not s.phone.plugged:
            s.phone.replug(2)

    phone = s.index_phone()
    s.phone.on_block = on_block
    if when == "between":
        damage(monkeypatch, lambda path: s.phone.plugged or s.phone.replug(2))
    s.plan((phone, RED), (phone, GREEN))
    run = s.run("move")
    assert s.phone.plugged == 1
    assert results(run) == [("copied", None)] * 2 and all(f.deletable and f.h1 == f.h3 for f in run.files)
    assert s.names() == {"red.jpg": content("red"), "green.jpg": content("green", 3000)}


def test_object_ids_from_the_index_are_never_used(s, monkeypatch):
    class Row(dict):
        def __getitem__(self, key):
            assert "object_id" not in key
            return super().__getitem__(key)

        def get(self, key, default=None):
            assert "object_id" not in key
            return super().get(key, default)

    real_files, real_find = s.media.media_files, PhoneFiles.find

    def find(self, dev, path, size, modified, known=None):
        assert known is None
        return real_find(self, dev, path, size, modified)

    s.plan((s.index_phone(), RED))
    monkeypatch.setattr(s.media, "media_files", lambda source: [Row(r) for r in real_files(source)])
    monkeypatch.setattr(s.media, "file_entry", None)
    monkeypatch.setattr(PhoneFiles, "find", find)
    run = s.run("move")
    assert results(run) == [("copied", None)]
    assert s.previews._phone_files == {}  # nor what the previews remember
    assert not any("object" in field for field in vars(run.files[0]))


def test_several_files_that_fit_are_copied_but_never_deletable(s):
    folder = s.phone.listings[1]
    twin = replace(folder.files[0], object_id="twin")
    s.phone.listings = [s.phone.listings[0], replace(folder, files=[*folder.files, twin])]
    s.phone.contents["twin"] = b"T" * 5000
    phone = s.index_phone()
    s.plan((phone, RED), (phone, GREEN))
    run = s.run("move")
    assert results(run) == [("copied", "ambiguous"), ("copied", None)]
    assert [f.deletable for f in run.files] == [False, True]


def test_a_twin_that_came_after_indexing(s):
    phone = s.index_phone()
    folder = s.phone.listings[1]
    s.phone.listings = [*s.phone.listings[:1], folder, FolderListing(CAMERA, "second folder", [
        replace(folder.files[0], object_id="twin")])]
    s.phone.contents["twin"] = content("red")
    s.plan((phone, RED))
    run = s.run("move")
    assert results(run) == [("copied", "ambiguous")] and not run.files[0].deletable


def test_one_path_with_several_sizes_in_the_index(s):
    """The plan says which one was meant, but nothing of that path is deletable."""
    folder = s.phone.listings[1]
    s.phone.listings = [s.phone.listings[0], replace(folder, files=[
        FileItem("red.jpg", 4, MTIME, "small"), *folder.files])]
    s.phone.contents["small"] = b"tiny"
    phone = s.index_phone()
    s.plan((phone, RED))
    assert s.transfers.plan.entries()[0]["size"] == 5000
    run = s.run("move")
    assert results(run) == [("copied", "ambiguous")] and s.names() == {"red.jpg": content("red")}


def test_an_incomplete_listing_leaves_a_doubt(s, monkeypatch):
    phone = s.index_phone()
    real = Device.object_info

    def object_info(self, object_id):
        if self.object(object_id) == "green.jpg":
            raise OSError("not readable")
        return real(self, object_id)

    monkeypatch.setattr(Device, "object_info", object_info)
    s.plan((phone, RED))
    run = s.run("move")
    assert results(run) == [("copied", "ambiguous")] and not run.files[0].deletable


def test_files_without_date_or_content_are_copied_but_not_deletable(s):
    s.phone.files[f"{CAMERA}/empty.jpg"] = b""
    s.phone.mtimes.update({f"{CAMERA}/empty.jpg": MTIME, RED: None})
    s.phone.update()
    phone = s.index_phone()
    s.plan((phone, RED), (phone, f"{CAMERA}/empty.jpg"))
    started = time.time()
    run = s.run("move")
    assert results(run) == [("copied", "no_date"), ("copied", "empty_file")]
    assert not any(f.deletable for f in run.files)
    assert s.names() == {"red.jpg": content("red"), "empty.jpg": b""}
    assert (s.target / "red.jpg").stat().st_mtime >= started - 5
    run = s.run("copy")
    assert results(run) == [("already_saved", None)] * 2


# ---------------------------------------------------------------- phones: trouble
def test_unplugged_while_copying(s):
    def on_block(name, count, position):
        if name == "green.jpg" and position == 1024:
            s.phone.unplugged = True

    phone, cam = s.index_phone(), s.index_cam(a__jpg=b"a", b__jpg=b"b")
    s.phone.on_block = on_block
    s.plan((phone, RED), (phone, GREEN), (cam, "a.jpg"), (phone, BLUE), (cam, "b.jpg"))
    run = s.run("move")
    assert run.state == "done"
    assert results(run) == [("copied", None), ("failed", "source_disconnected"), ("copied", None),
                            ("skipped", "source_disconnected"), ("copied", None)]
    assert [f.deletable for f in run.files] == [True, False, True, False, True]
    assert sorted(s.names()) == ["a.jpg", "b.jpg", "red.jpg"]
    assert s.phone.reads == {"red.jpg": 2, "green.jpg": 1}
    assert [e["status"] for e in s.log(run) if e["event"] == "file"] == ["copied", "failed", "skipped", "copied", "copied"]


def test_unplugged_while_reading_again(s):
    def on_block(name, count, position):
        if name == "red.jpg" and count == 2 and position == 1024:
            s.phone.unplugged = True

    phone = s.index_phone()
    s.phone.on_block = on_block
    s.plan((phone, RED), (phone, GREEN))
    run = s.run("move")
    assert results(run) == [("copied", "second_read_failed"), ("skipped", "source_disconnected")]
    assert run.files[0].detail == "source_disconnected" and run.files[0].copy == str(s.target / "red.jpg")
    assert not any(f.deletable for f in run.files) and s.names() == {"red.jpg": content("red")}


def test_unplugged_before_the_first_file(s):
    phone = s.index_phone()
    s.phone.unplugged = True  # still in the list of the devices
    s.plan((phone, RED), (phone, GREEN))
    assert results(s.run()) == [("failed", "source_disconnected"), ("skipped", "source_disconnected")]
    s.phone.connected = False
    assert results(s.run()) == [("skipped", "source_disconnected")] * 2
    assert s.names() == {}


@pytest.mark.parametrize("saved", [False, True])
def test_the_second_reading_differs(s, saved):
    phone = s.index_phone()
    s.plan((phone, RED))
    if saved:
        s.run("copy")
        s.phone.reads.clear()
    s.phone.delivers["red.jpg", 2] = b"!" + content("red")[1:]
    run = s.run("move")
    red = run.files[0]
    assert results(run) == [("already_saved" if saved else "copied", "second_read_differs")]
    assert not red.deletable and red.h1 == red.h2 != red.h3 and s.names() == {"red.jpg": content("red")}


@pytest.mark.parametrize("data", [content("red")[:-1], content("red")[:2048], b"", content("red") + b"more"])
def test_a_reading_of_the_wrong_length(s, data):
    """The phone reports no error. Once may happen, twice is a failure."""
    phone = s.index_phone()
    s.plan((phone, RED), (phone, GREEN))
    s.phone.delivers["red.jpg", 1] = data
    run = s.run("move")
    assert results(run) == [("copied", None)] * 2 and s.names()["red.jpg"] == content("red")
    shutil.rmtree(s.target)
    s.target.mkdir()

    s.phone.reads.clear()
    s.phone.delivers["red.jpg", 2] = data
    run = s.run("move")
    assert results(run) == [("failed", "incomplete_read"), ("copied", None)]
    assert sorted(s.names()) == ["green.jpg"] and not run.files[0].deletable

    s.phone.reads.clear()
    s.phone.delivers = {("red.jpg", 2): data, ("red.jpg", 3): data}
    run = s.run("move")
    assert results(run) == [("copied", "second_read_failed"), ("already_saved", None)]
    assert run.files[0].detail.startswith("incomplete_read") and not run.files[0].deletable


def test_a_phone_that_delivers_nothing_is_given_up(s):
    def on_block(name, count, position):
        raise RuntimeError("COMError 0x80004005")

    count = DEVICE_ERRORS + 5
    s.phone.files = {f"{CAMERA}/p{i:02}.jpg": content(f"p{i}", 100) for i in range(count)}
    s.phone.mtimes = dict.fromkeys(s.phone.files, MTIME)
    s.phone.update()
    phone = s.index_phone()
    s.phone.on_block = on_block
    s.plan(*((phone, path) for path in s.phone.files))
    run = s.run()
    assert results(run) == [("failed", "device_error")] * DEVICE_ERRORS + [("skipped", "device_error")] * 5
    assert s.names() == {} and "0x80004005" in run.files[0].detail


def test_files_that_are_gone_or_different(s):
    phone, cam = s.index_phone(), s.index_cam(gone__jpg=b"g", new__jpg=b"old", date__jpg=b"d", ok__jpg=b"ok")
    s.plan((phone, RED), (phone, GREEN), (phone, BLUE), (phone, f"{CAMERA}/never.jpg"),
           (cam, "gone.jpg"), (cam, "new.jpg"), (cam, "date.jpg"), (cam, "never.jpg"), (cam, "ok.jpg"))
    del s.phone.files[RED]
    s.phone.files[GREEN] = b"green, but shorter"
    s.phone.mtimes[BLUE] += 60
    s.phone.update()
    (s.cam / "gone.jpg").unlink()
    (s.cam / "new.jpg").write_bytes(b"newer")
    os.utime(s.cam / "date.jpg", (MTIME + 5, MTIME + 5))
    run = s.run("move")
    missing, changed, unknown = ("skipped", "file_missing"), ("skipped", "file_changed"), ("skipped", "not_indexed")
    assert results(run) == [missing, changed, changed, unknown, missing, changed, changed, unknown, ("copied", None)]
    assert s.names() == {"ok.jpg": b"ok"}


def test_a_source_that_was_never_indexed(s):
    s.plan((s.index_cam(a__jpg=b"a"), "a.jpg"))
    entries = [dict(s.transfers.plan.entries()[0], source="vol-deadbeef")]
    s.transfers.plan.replace(json.dumps({"entries": entries}).encode())
    assert results(s.run()) == [("skipped", "not_indexed")]


def test_names_windows_does_not_allow_are_skipped(s):
    s.phone.files = {f"{CAMERA}/{name}": content("bad", 50)
                     for name in ("a:b.jpg", "what?.jpg", "a*.jpg", "CON.jpg", "con .jpg")}
    s.phone.files.update({f"{OTHER}./fine.jpg": b"x", RED: content("red")})  # folders of a phone do not matter
    s.phone.mtimes = dict.fromkeys(s.phone.files, MTIME)
    s.phone.update()
    phone = s.index_phone()
    put(s.target / "a", b"host of a stream")
    s.plan(*((phone, path) for path in s.phone.files))
    assert s.transfers.check()["skipped"] == {"invalid_name": 5}
    run = s.run("move")
    assert results(run) == [("skipped", "invalid_name")] * 5 + [("copied", None)] * 2
    assert s.names() == {"a": b"host of a stream", "red.jpg": content("red"), "fine.jpg": b"x"}
    if os.name == "nt":
        with pytest.raises(OSError):
            open(str(s.target / "a") + ":b.jpg", "rb")


# ---------------------------------------------------------------- local originals: trouble
def test_an_original_that_changes_while_it_is_read(s, monkeypatch):
    cam = s.index_cam(a__jpg=b"a" * 100)
    real = media_transfer._Writer.write

    def write(self, block):
        real(self, block)
        os.utime(s.cam / "a.jpg", (MTIME + 9, MTIME + 9))

    monkeypatch.setattr(media_transfer._Writer, "write", write)
    s.plan((cam, "a.jpg"))
    assert results(s.run("move")) == [("failed", "source_changed")] and s.names() == {}


@windows_only
def test_a_locked_original(s):
    import ctypes

    cam = s.index_cam(a__jpg=b"a", b__jpg=b"b")
    s.plan((cam, "a.jpg"), (cam, "b.jpg"))
    handle = media_transfer._kernel32.CreateFileW(str(s.cam / "a.jpg"), 0x80000000, 0, None, 3, 0, None)
    assert handle != ctypes.c_void_p(-1).value
    try:
        run = s.run("move")
    finally:
        media_transfer._kernel32.CloseHandle(handle)
    assert results(run) == [("failed", "source_locked"), ("copied", None)] and s.names() == {"b.jpg": b"b"}


def test_a_drive_that_is_gone_says_nothing_about_its_files(s, monkeypatch):
    cam, phone = s.index_cam(a__jpg=b"a", b__jpg=b"b"), s.index_phone()
    s.plan((cam, "a.jpg"), (cam, "b.jpg"), (phone, RED))
    run_dir = s.cam.with_name("unplugged")
    real = media_transfer.TransferRun.run
    monkeypatch.setattr(media_transfer.TransferRun, "run", lambda self: (os.rename(s.cam, run_dir), real(self)))
    assert results(s.run()) == [("failed", "source_disconnected"), ("skipped", "source_disconnected"), ("copied", None)]


@pytest.mark.parametrize("kind", ["folder", "junction", "symbolic link"])
def test_only_a_plain_file_is_an_original(s, kind):
    cam = s.index_cam(a__jpg=b"a" * 10)
    s.plan((cam, "a.jpg"))
    moved = s.tmp / "elsewhere.jpg"
    os.rename(s.cam / "a.jpg", moved)
    if kind == "folder":
        (s.cam / "a.jpg").mkdir()
    elif kind == "junction":
        if not make_junction(s.cam / "a.jpg", s.target):
            pytest.skip("no junctions here")
    else:
        try:
            os.symlink(moved, s.cam / "a.jpg")
        except OSError:
            pytest.skip("no symbolic links without the privilege")
    assert results(s.run("move")) == [("skipped", "not_a_file")] and s.names() == {}


# ---------------------------------------------------------------- target folders: trouble
def failing_open(monkeypatch, exc):
    def fake(path, *args, **kwargs):
        if str(path).endswith(".part"):
            raise exc
        return open(path, *args, **kwargs)

    monkeypatch.setattr(media_transfer, "open", fake, raising=False)


@pytest.mark.parametrize("exc, reason", [
    (PermissionError(errno.EACCES, "denied"), "target_not_writable"),
    (OSError(errno.EROFS, "read-only"), "target_not_writable"),
    (OSError(errno.EIO, "broken"), "write_error"),
    (OSError(errno.ENOSPC, "full"), "insufficient_space"),
    (RuntimeError("a bug"), "unexpected_error"),
])
def test_a_target_folder_that_cannot_be_written_to(s, monkeypatch, exc, reason):
    phone = s.index_phone()
    failing_open(monkeypatch, exc)
    s.plan((phone, RED), (phone, GREEN))
    run = s.run("move")
    assert run.state == "done" and results(run) == [("failed", reason)] * 2
    assert s.names() == {} and s.phone.reads == {}


def test_a_target_folder_that_vanishes(s):
    cam = s.index_cam(a__jpg=b"a", b__jpg=b"b", c__jpg=b"c")
    other = s.tmp / "other"
    other.mkdir()
    s.plan((cam, "a.jpg"), (cam, "b.jpg", other), (cam, "c.jpg"))
    real = s.transfers.prepare

    def prepare(mode):
        prepared = real(mode)
        s.target.rmdir()
        return prepared

    s.transfers.prepare = prepare
    assert results(s.run()) == [("failed", "target_missing"), ("copied", None), ("failed", "target_missing")]
    assert not s.target.exists() and s.names(other) == {"b.jpg": b"b"}


def test_the_drive_is_full_in_the_middle_of_a_file(s, monkeypatch):
    real = media_transfer._Writer.write

    class Full:
        def __init__(self, out):
            self.out = out

        def write(self, block):
            if self.out.tell() >= 2048:
                raise OSError(errno.ENOSPC, "No space left on device")
            return self.out.write(block)

    def write(self, block):
        if self.size == 5000 and not isinstance(self.out, Full):
            self.out = Full(self.out)
        real(self, block)

    monkeypatch.setattr(media_transfer._Writer, "write", write)
    phone = s.index_phone()
    s.plan((phone, RED), (phone, GREEN))
    run = s.run("move")
    assert results(run) == [("failed", "insufficient_space"), ("copied", None)]
    assert sorted(s.names()) == ["green.jpg"] and s.phone.reads["red.jpg"] == 1  # not the fault of the phone


def test_space_is_checked_before_every_file(s, monkeypatch):
    phone = s.index_phone()
    s.plan((phone, RED), (phone, GREEN), (phone, BLUE))
    monkeypatch.setattr(media_transfer, "_free", lambda folder: 4000)
    run = s.run()
    assert results(run) == [("failed", "insufficient_space"), ("copied", None), ("failed", "insufficient_space")]
    assert s.phone.reads == {"green.jpg": 1}


def test_long_names_and_paths(s):
    name = "n" * 251 + ".jpg"
    cam = s.index_cam(**{name.replace(".", "__"): b"long", "a__jpg": b"a"})
    put(s.target / name, b"other")
    deep = s.target
    while len(str(deep)) < 300:
        deep = deep / ("d" * 40)
    try:
        deep.mkdir(parents=True)
    except OSError:
        deep = s.target
    s.plan((cam, name), (cam, "a.jpg", deep))
    run = s.run("move")
    assert run.state == "done" and results(run) == [("failed", "path_too_long"), ("copied", None)]
    assert (deep / "a.jpg").read_bytes() == b"a" and (s.target / name).read_bytes() == b"other"


def test_an_existing_file_with_the_name_of_the_part_file_stays(s, monkeypatch):
    s.parts_expected = True
    real = RunLog.add

    def add(self, *events):
        real(self, *events)
        if events[0]["event"] == "part":
            put(Path(events[0]["part"]), b"foreign")

    monkeypatch.setattr(RunLog, "add", add)
    s.plan((s.index_phone(), RED))
    assert results(s.run()) == [("failed", "write_error")]
    assert [p.read_bytes() for p in s.parts()] == [b"foreign"]


# ---------------------------------------------------------------- cancelling
def test_cancel_after_the_file(s):
    phone = s.index_phone()
    s.phone.on_block = lambda name, count, position: s.transfers.cancel()
    s.plan((phone, RED), (phone, GREEN), (phone, BLUE))
    run = s.run("move")
    assert run.state == "cancelled" and run.error is None
    assert results(run) == [("copied", None)] + [("not_processed", "cancelled")] * 2
    assert run.files[0].deletable and s.names() == {"red.jpg": content("red")}
    assert [e.get("status") for e in s.log(run) if e["event"] == "file"] == ["copied", "not_processed", "not_processed"]
    assert s.transfers.cancel() is False


def test_cancel_in_the_middle_of_a_file(s):
    seen = []

    def on_block(name, count, position):
        if position == 2048:
            seen.extend(s.parts())
            s.transfers.cancel(now=True)

    phone = s.index_phone()
    s.phone.on_block = on_block
    s.plan((phone, RED), (phone, GREEN))
    run = s.run("move")
    assert run.state == "cancelled" and results(run) == [("not_processed", "cancelled")] * 2
    assert len(seen) == 1 and s.names() == {} and s.phone.reads == {"red.jpg": 1}


def test_cancel_in_the_middle_of_a_local_file(s, monkeypatch):
    cam = s.index_cam(a__jpg=b"a" * (CHUNK + 1))
    real = media_transfer._Writer.write
    monkeypatch.setattr(media_transfer._Writer, "write",
                        lambda self, block: (real(self, block), s.transfers.cancel(now=True)))
    s.plan((cam, "a.jpg"))
    assert results(s.run("move")) == [("not_processed", "cancelled")]
    assert s.names() == {} and (s.cam / "a.jpg").read_bytes() == b"a" * (CHUNK + 1)


@pytest.mark.parametrize("phase", ["verifying", "second_read"])
def test_cancel_while_checking(s, monkeypatch, phase):
    real = media_transfer.TransferRun._begin

    def begin(self, name):
        if name == phase:
            self.cancel(now=True)
        real(self, name)

    monkeypatch.setattr(media_transfer.TransferRun, "_begin", begin)
    s.plan((s.index_phone(), RED))
    run = s.run("move")
    if phase == "verifying":  # nobody knows whether the copy is right
        assert run.state == "cancelled" and results(run) == [("not_processed", "cancelled")] and s.names() == {}
    else:
        assert run.state == "done" and results(run) == [("copied", "second_read_cancelled")]
        assert s.names() == {"red.jpg": content("red")}
    assert not run.files[0].deletable


def test_cancel_while_the_phone_is_busy(s):
    phone = s.index_phone()
    s.plan((phone, RED))
    with wpd.LOCK:
        run = s.start()
        time.sleep(0.05)
        assert run.state == "running" and s.phone.reads == {}
        s.transfers.cancel(now=True)
        s.transfers.wait(5)
        assert run.finished
    assert results(run) == [("not_processed", "cancelled")]


# ---------------------------------------------------------------- whatever else happens
def test_an_unexpected_error_in_the_run(s, monkeypatch):
    real = media_transfer.TransferRun._process

    def process(self, f):
        if f.nr == 2:
            self._set(f, "running")
            raise RuntimeError("a bug")
        real(self, f)

    monkeypatch.setattr(media_transfer.TransferRun, "_process", process)
    phone = s.index_phone()
    s.plan((phone, RED), (phone, GREEN), (phone, BLUE))
    run = s.run("move")
    assert (run.state, run.error) == ("error", "unexpected_error")
    assert results(run) == [("copied", None)] + [("not_processed", "unexpected_error")] * 2
    assert s.log(run)[-1]["state"] == "error"
    monkeypatch.undo()
    assert results(s.run()) == [("already_saved", None), ("copied", None), ("copied", None)]


@pytest.mark.parametrize("place", ["_Writer.write", "TransferRun._set_date", "TransferRun._rename"])
def test_an_unexpected_error_with_a_file_leaves_no_part_file(s, monkeypatch, place):
    def bug(*args):
        raise ZeroDivisionError

    cls, _, method = place.partition(".")
    cam = s.index_cam(a__jpg=b"a")
    monkeypatch.setattr(getattr(media_transfer, cls), method, bug)
    s.plan((cam, "a.jpg"))
    run = s.run("move")
    assert run.state == "done" and results(run) == [("failed", "unexpected_error")] and s.names() == {}


# ---------------------------------------------------------------- the log
def test_without_a_log_there_is_no_run(s):
    s.plan((s.index_phone(), RED))
    put(s.transfers.folder, b"a file where the folder should be")
    with pytest.raises(TransferError) as caught:
        s.start()
    assert (caught.value.code, caught.value.status) == ("log_not_writable", 500)
    assert s.transfers.run is None and s.names() == {} and s.phone.reads == {}


@pytest.mark.parametrize("event, first, names", [
    ("part", ("not_processed", "log_not_writable"), []),                  # before anything is written
    ("file", ("copied", "log_not_writable"), ["red.jpg"]),                # copied, but nothing proves it
])
def test_the_run_stops_when_the_log_cannot_be_written(s, monkeypatch, event, first, names):
    real = os.fsync

    def fsync(fd):
        real(fd)
        run_log = s.transfers.folder / os.listdir(s.transfers.folder)[0]
        if read_log(run_log)[-1]["event"] == event and os.fstat(fd).st_ino == os.stat(run_log).st_ino:
            raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(media_transfer.os, "fsync", fsync)
    phone = s.index_phone()
    s.plan((phone, RED), (phone, GREEN))
    run = s.run("move")
    assert (run.state, run.error) == ("error", "log_not_writable")
    assert results(run) == [first, ("not_processed", "log_not_writable")]
    assert sorted(s.names()) == names and not any(f.deletable for f in run.files)
    assert run.status()["deletable"]["files"] == 0 and "green.jpg" not in s.phone.reads


def test_the_log_is_only_appended_to_and_belongs_to_one_writer(tmp_path):
    path = tmp_path / "runs" / f"{'a' * 32}.jsonl"
    first = RunLog(path, new=True)
    first.add({"event": "x", "name": "Grüße\n\udc80"})
    for new in (True, False):
        with pytest.raises(OSError):
            RunLog(path, new=new)
    assert read_log(path)[0]["name"] == "Grüße\n\udc80" and "Grüße" in path.read_text("utf-8")
    first.close()
    with pytest.raises(LogError):
        first.add({"event": "late"})
    with open(path, "ab") as f:
        f.write(b'{"event": "broken o')
    again = RunLog(path, new=False)
    again.add({"event": "y"}, {"event": "z"})
    again.close()
    assert [e["event"] for e in read_log(path)] == ["x", "y", "z"]


# ---------------------------------------------------------------- part files of earlier runs
def broken_off(s, run_id="ab" * 16, nr=1, folder=None, volume=..., concluded=False, name=None) -> Path:
    """The log and the part file of a run that ended in the middle."""
    folder = folder or s.target
    part = folder / (name or f".ssw-{run_id}-{nr}.part")
    run_log = RunLog(s.transfers.folder / f"{run_id}.jsonl", new=True)
    run_log.add({"event": "run", "run": run_id})
    run_log.add({"event": "part", "nr": nr, "part": str(part),
                 "volume": volume_serial(str(s.target)) if volume is ... else volume})
    if concluded:
        run_log.add({"event": "file", "nr": nr, "status": "copied", "leftover": None})
    run_log.close()
    if folder.is_dir():
        put(part, b"unfinished")
    s.parts_expected = True
    return part


def test_clean_up_removes_the_part_files_in_the_logs(s):
    part = broken_off(s)
    s.transfers.clean_up_in_background().join(10)
    assert not part.exists()
    events = read_log(s.transfers.folder / f"{'ab' * 16}.jsonl")
    assert events[-2]["event"] == "part_removed" and events[-2]["part"] == str(part)
    assert events[-1]["event"] == "closed" and events[-1]["interrupted"] is True
    put(part, b"not ours any more")
    s.transfers.clean_up()
    assert part.exists()


def test_clean_up_after_a_line_that_broke_off(s):
    part = broken_off(s)
    with open(s.transfers.folder / f"{'ab' * 16}.jsonl", "ab") as f:
        f.write(b'{"event": "file", "nr": 1, "lef')
    s.transfers.clean_up()
    assert not part.exists() and read_log(s.transfers.folder / f"{'ab' * 16}.jsonl")[-1]["event"] == "closed"


def test_clean_up_leaves_everything_else_alone(s):
    others = [put(s.target / name, b"foreign") for name in (
        f".ssw-{'cd' * 16}-1.part",        # no log
        f".ssw-{'ab' * 16}-2.part",        # not in the log
        ".ssw-notes.part", "photo.jpg")]
    others.append(broken_off(s, "ef" * 16, concluded=True))
    others.append(broken_off(s, "01" * 16, name="precious.jpg"))
    others.append(broken_off(s, "02" * 16, name=f".ssw-{'03' * 16}-1.part"))  # of another run
    others.append(broken_off(s, "04" * 16, name=f".ssw-{'04' * 16}-1.part.jpg"))
    folder = s.target / f".ssw-{'05' * 16}-1.part"
    broken_off(s, "05" * 16).unlink()
    folder.mkdir()
    for path in (r"\\server.invalid\share", "relative", str(s.target) + r"\x\.."):
        run_id = hashlib.md5(path.encode()).hexdigest()
        run_log = RunLog(s.transfers.folder / f"{run_id}.jsonl", new=True)
        run_log.add({"event": "part", "nr": 1, "part": os.path.join(path, f".ssw-{run_id}-1.part"), "volume": 1})
        run_log.close()
    part = broken_off(s)
    s.transfers.clean_up()
    assert all(p.exists() for p in others) and folder.is_dir() and not part.exists()


def test_clean_up_waits_for_the_right_drive(s):
    part = broken_off(s, volume=12345)  # another drive has the letter at the moment
    away = s.tmp / "stick"
    elsewhere = broken_off(s, "cd" * 16, folder=away)
    for _ in range(2):
        s.transfers.clean_up()
        assert part.exists() and [e["event"] for e in read_log(s.transfers.folder / f"{'cd' * 16}.jsonl")] == ["run", "part"]
    put(elsewhere, b"plugged in again")
    s.transfers.clean_up()
    assert not elsewhere.exists()


def test_clean_up_does_not_touch_a_run_that_is_going_on(s):
    gate, reading = threading.Event(), threading.Event()

    def on_block(name, count, position):
        if position == 2048:
            reading.set()
            gate.wait(10)

    phone = s.index_phone()
    s.phone.on_block = on_block
    s.plan((phone, RED))
    run = s.start()
    try:
        assert reading.wait(10) and len(s.parts()) == 1
        TransferManager(s.media, s.transfers.plan).clean_up()  # a second instance with the same data folder
        assert len(s.parts()) == 1
    finally:
        gate.set()
    assert results(s.finish(run)) == [("copied", None)]


HOLDER = """
import sys, time
from pathlib import Path
from sizeseekerweb.media_transfer import RunLog
from sizeseekerweb.media_sources import volume_serial
log_file, part = Path(sys.argv[1]), Path(sys.argv[2])
run_log = RunLog(log_file, new=True)
run_log.add({"event": "part", "nr": 1, "part": str(part), "volume": volume_serial(str(part.parent))})
part.write_bytes(b"half")
print("ready", flush=True)
time.sleep(60)
"""


def test_clean_up_after_another_instance_was_killed(s):
    s.parts_expected = True
    run_id = "ab" * 16
    part = s.target / f".ssw-{run_id}-1.part"
    process = subprocess.Popen([sys._base_executable, "-c", HOLDER, str(s.transfers.folder / f"{run_id}.jsonl"), str(part)],
                               stdout=subprocess.PIPE, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    try:
        assert process.stdout.readline().strip() == b"ready"
        s.transfers.clean_up()
        assert part.read_bytes() == b"half"
    finally:
        process.kill()
        process.communicate()
    s.transfers.clean_up()
    assert not part.exists()


def test_a_part_file_that_could_not_be_removed_is_removed_at_the_next_start(s, monkeypatch):
    s.parts_expected = True
    phone = s.index_phone()
    s.phone.on_block = lambda name, count, position: position and s.transfers.cancel(now=True)
    s.plan((phone, RED))
    real = os.remove

    def remove(path):
        if str(path).endswith(".part"):
            raise PermissionError(errno.EACCES, "a virus scanner")
        real(path)

    monkeypatch.setattr(media_transfer.os, "remove", remove)
    run = s.run()
    [part] = s.parts()
    assert run.files[0].leftover == str(part)
    s.transfers.clean_up()
    assert part.exists()
    monkeypatch.setattr(media_transfer.os, "remove", real)
    s.transfers.clean_up()
    assert s.parts() == []
    events = s.log(run)
    assert events[-1]["event"] == "closed" and events[-1]["interrupted"] is False


# ---------------------------------------------------------------- together with previews
def test_previews_and_a_run_share_the_phone(s):
    s.phone.files = {f"{CAMERA}/p{i:02}.jpg": content(f"p{i}", 3000) for i in range(30)}
    s.phone.mtimes = dict.fromkeys(s.phone.files, MTIME)
    s.phone.thumbs = {f"p{i:02}.jpg": jpeg_bytes((16, 12)) for i in range(30)}
    s.phone.update()
    phone = s.index_phone()
    free = []

    def look():  # somebody else who needs the phone
        while not s.transfers.run.finished:
            if wpd.LOCK.acquire(timeout=0.5):
                free.append(s.transfers.run.status()["files_done"])
                wpd.LOCK.release()
            time.sleep(0.001)

    s.phone.on_block = lambda name, count, position: time.sleep(0.001)
    s.plan(*((phone, path) for path in s.phone.files))
    s.previews.start(phone)
    run = s.start("move")
    other = threading.Thread(target=look)
    other.start()
    s.finish(run)
    other.join()
    s.previews.wait()
    tiles = s.previews.status()["run"]
    assert (tiles["state"], tiles["made"], tiles["errors"]) == ("done", 30, 0)
    assert all(f.status == "copied" and f.deletable for f in run.files)
    assert len(set(free)) > 3  # not locked for the whole run


def test_progress_counts_every_reading(s):
    seen = []

    def look():
        status = s.transfers.run.status() if s.transfers.run else None
        if status and status["current"]:
            seen.append((status["bytes_done"], status["current"]["phase"], status["current"]["bytes"]))

    real = media_transfer.TransferRun.tick
    phone, cam = s.index_phone(), s.index_cam(a__jpg=b"a" * 1000)
    s.plan((phone, BLUE), (cam, "a.jpg"))

    def tick(self, count):
        real(self, count)
        look()

    media_transfer.TransferRun.tick = tick
    try:
        run = s.run("move")
    finally:
        media_transfer.TransferRun.tick = real
    assert run.status()["bytes"] == run.status()["bytes_done"] == 3 * 9000 + 2 * 1000
    done = [d for d, _phase, _bytes in seen]
    assert done == sorted(done) and (9000, "copying", 9000) in seen and (18000, "verifying", 9000) in seen
    assert (19024, "second_read", 1024) in seen


# ---------------------------------------------------------------- API
@pytest.fixture
def api(s, manager, index, settings, scan_roots):
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots, s.media), base_url=BASE_URL)
    s.transfers = s.media.transfers
    client.world = s
    yield client
    stop_previews(s.media)


def post(client, mode="copy"):
    return client.post("/api/media/runs", json={"mode": mode}, headers=WRITE_HEADERS)


def refusal(response) -> tuple:
    return response.status_code, response.json()["detail"]["code"]


def test_runs_need_the_custom_header(api):
    s = api.world
    s.plan((s.index_phone(), RED))
    r = api.post("/api/media/runs", json={"mode": "copy"})
    assert refusal(r) == (403, "forbidden_origin")
    assert api.get("/api/media/runs/current").json() == {"run": None} and not s.transfers.folder.exists()
    gate = threading.Event()
    s.phone.on_block = lambda name, count, position: gate.wait(10)
    assert post(api).status_code == 202
    assert refusal(api.delete("/api/media/runs/current?now=true")) == (403, "forbidden_origin")
    gate.set()
    s.transfers.wait()
    assert s.transfers.run.state == "done"


def test_a_run_over_the_api(api):
    s = api.world
    phone = s.index_phone()
    assert refusal(post(api)) == (409, "nothing_planned")
    s.plan((phone, RED, None))
    assert refusal(post(api)) == (409, "nothing_planned")
    check = api.get("/api/media/runs/check").json()
    assert (check["ready"], check["error"]["code"], check["without_target"]) == (False, "nothing_planned", 1)
    s.plan((phone, RED), (phone, GREEN), (phone, BLUE, None), (phone, f"{CAMERA}/no.jpg"))
    check = api.get("/api/media/runs/check").json()
    assert check["ready"] and check["error"] is None
    assert (check["files"], check["bytes"], check["skipped"], check["without_target"]) == (2, 8000, {"not_indexed": 1}, 1)
    [drive] = check["drives"]
    assert (drive["files"], drive["needed"], drive["enough"]) == (2, 8000, True) and drive["free"] > 8000
    assert str(s.target).lower().startswith(drive["drive"].lower())
    assert s.names() == {} and not s.transfers.folder.exists()
    for body in ({}, {"mode": "delete"}, {"mode": None}):
        assert api.post("/api/media/runs", json=body, headers=WRITE_HEADERS).status_code == 422

    gate, reading = threading.Event(), threading.Event()
    s.phone.on_block = lambda name, count, position: (reading.set(), gate.wait(10))
    r = post(api, "move")
    assert r.status_code == 202 and (r.json()["run"]["mode"], r.json()["run"]["files"]) == ("move", 3)
    run_id = r.json()["run"]["id"]
    assert reading.wait(10)
    assert refusal(post(api)) == (409, "run_running")
    assert api.get("/api/media/runs/check").json()["error"]["code"] == "run_running"
    status = api.get("/api/media/runs/current").json()["run"]
    assert status["state"] == "running" and status["cancelling"] is None
    assert (status["current"]["path"], status["current"]["phase"]) == (RED, "copying")
    assert api.get(f"/api/media/runs/{run_id}/log").status_code == 200  # readable while it is written
    assert api.delete("/api/media/runs/current", headers=WRITE_HEADERS).json() == {"cancelled": True}
    assert api.get("/api/media/runs/current").json()["run"]["cancelling"] == "after_file"
    gate.set()
    s.transfers.wait()
    assert api.delete("/api/media/runs/current", headers=WRITE_HEADERS).json() == {"cancelled": False}
    status = api.get("/api/media/runs/current").json()["run"]
    assert (status["state"], status["files_done"], status["deletable"]["files"]) == ("cancelled", 3, 1)
    assert {k: v for k, v in status["counts"].items() if v} == {"copied": 1, "not_processed": 1, "skipped": 1}

    files = api.get("/api/media/runs/current/files").json()
    assert files["run"] == run_id and not files["more"] and files["revision"] == status["revision"]
    by_path = {f["path"]: f for f in files["files"]}
    assert by_path[RED]["deletable"] and by_path[RED]["h3"] == sha(content("red"))
    assert "object_id" not in by_path[RED]


def test_the_list_of_files_can_be_followed(api):
    s = api.world
    phone = s.index_phone()
    s.plan((phone, RED), (phone, GREEN), (phone, BLUE))

    def get(**params):
        return api.get("/api/media/runs/current/files", params=params).json()

    assert get() == {"run": None, "revision": 0, "more": False, "files": []}
    gate, reading = threading.Event(), threading.Event()
    s.phone.on_block = lambda name, count, position: name == "green.jpg" and (reading.set(), gate.wait(10))
    post(api)
    assert reading.wait(10)
    known, since, pages = {}, 0, 0
    while True:
        page = get(since=since, limit=2)
        known.update((f["nr"], f["status"]) for f in page["files"])
        since, pages = page["revision"], pages + 1
        if not page["more"]:
            break
    assert known == {1: "copied", 2: "running", 3: "waiting"} and pages == 2
    assert get(since=since)["files"] == []
    gate.set()
    s.transfers.wait()
    assert {f["nr"]: f["status"] for f in get(since=since)["files"]} == {2: "copied", 3: "copied"}
    assert api.get("/api/media/runs/current/files?limit=0").status_code == 422


def test_the_status_stays_small_and_fast(s):
    s.phone.files = {f"{CAMERA}/p{i:05}.jpg": b"x" for i in range(10_000)}
    s.phone.mtimes = dict.fromkeys(s.phone.files, MTIME)
    s.phone.update()
    phone = s.index_phone()
    s.plan(*((phone, path) for path in s.phone.files))
    s.phone.unplugged = True
    run = s.run()
    assert run.status()["counts"]["skipped"] == 9_999
    assert len(json.dumps(run.status())) < 2000
    started = time.perf_counter()
    for _ in range(10):
        run.status()
        run.changes(run.revision, 1000)
    assert time.perf_counter() - started < 1


def test_a_missing_target_folder_is_not_created(api):
    s = api.world
    s.plan((s.index_phone(), RED))
    s.target.rmdir()
    r = post(api)
    assert refusal(r) == (404, "target_not_found") and r.json()["detail"]["target"] == str(s.target)
    assert api.get("/api/media/runs/check").json()["error"]["code"] == "target_not_found"
    assert not s.target.exists() and s.transfers.run is None


def test_not_enough_space(api, monkeypatch):
    s = api.world
    phone = s.index_phone()
    second = s.target / "second"
    second.mkdir()
    s.plan((phone, RED), (phone, GREEN, second), (phone, BLUE, second))
    monkeypatch.setattr(media_transfer.shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(1, 1, 16_999))
    r = post(api, "move")
    assert refusal(r) == (507, "insufficient_space")
    [drive] = r.json()["detail"]["drives"]  # both folders together
    assert (drive["needed"], drive["free"], drive["enough"], drive["files"]) == (17_000, 16_999, False, 3)
    assert drive["drive"] in r.json()["detail"]["message"] and "17000" in r.json()["detail"]["message"]
    check = api.get("/api/media/runs/check").json()
    assert not check["ready"] and check["error"]["drives"] == check["drives"] == [drive]
    assert s.transfers.run is None and not s.transfers.folder.exists()
    put(second / "green.jpg", b"g" * 3000)  # might be the copy already
    assert api.get("/api/media/runs/check").json()["drives"][0]["needed"] == 14_000
    assert post(api).status_code == 202


def test_the_log_over_the_api_also_after_a_restart(api, manager, index, settings, scan_roots):
    s = api.world
    s.plan((s.index_phone(), RED))
    run_id = post(api).json()["run"]["id"]
    s.transfers.wait()
    media = MediaIndexManager(s.tmp / "data", s.media.provider)
    PreviewManager(media, tools=Tools(), auto=False)
    restarted = TestClient(create_app(PORT, manager, index, settings, scan_roots, media), base_url=BASE_URL)
    assert restarted.get("/api/media/runs/current").json() == {"run": None}
    r = restarted.get(f"/api/media/runs/{run_id}/log")
    assert r.status_code == 200 and r.headers["content-type"] == "text/plain; charset=utf-8"
    assert [json.loads(line)["event"] for line in r.text.splitlines()] == ["run", "part", "file", "end"]
    put(s.transfers.folder.parent / "secret.jsonl", b"secret")
    for bad in ("0" * 32, run_id.upper(), run_id + "%0A", run_id[:-1], "current", "..%2Fsecret", "..%5Csecret",
                f"{run_id}.jsonl", "C:%5Cx"):
        r = restarted.get(f"/api/media/runs/{bad}/log")
        assert r.status_code == 404 and "secret" not in r.text, bad
