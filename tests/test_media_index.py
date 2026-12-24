import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime

import pytest

from sizeseekerweb import media_index
from sizeseekerweb.media_index import (
    FolderNotFoundError,
    InvalidPathError,
    MediaIndexBusyError,
    MediaIndexManager,
    NotIndexedError,
    SourceDisconnectedError,
    UnknownSourceError,
    clean_path,
)
from sizeseekerweb.media_sources import FileItem, FolderListing, MediaSource, SourceRegistry

from .conftest import write

MTIME = datetime(2025, 5, 1, 12, 0).timestamp()
# The app starts a run of an added folder and ends while it is going (Ctrl+C, "Quit" in the tray):
# the thread of the run goes with the process, after the first folder.
APP_ENDS_DURING_A_RUN = """
import sys, threading
from pathlib import Path
from sizeseekerweb import media_index
from sizeseekerweb.media_sources import SourceRegistry

data, source_id = Path(sys.argv[1]), sys.argv[2]
underway = threading.Event()
add_folder = media_index.MediaIndexBuild._add_folder

def first_folder_then_on(self, *args):
    add_folder(self, *args)
    underway.set()
    threading.Event().wait()

media_index.MediaIndexBuild._add_folder = first_folder_then_on
registry = SourceRegistry(data / "media" / "sources.json", drives=lambda: [], phones=lambda: [])
media_index.MediaIndexManager(data, registry).start(source_id)
sys.exit(0 if underway.wait(30) else 2)
"""


class FakeMtpSource(MediaSource):
    """Stands in for a phone: fixed listings, nothing real is opened."""

    type = "mtp"
    kind = "phone"

    def __init__(self, listings, source_id="mtp-00112233445566aa", name="Fake Phone", gate=None):
        self.id, self.name, self.listings, self.gate = source_id, name, listings, gate
        self.walking = threading.Event()

    def space(self):
        return 1000, 400

    def walk(self, cancel=None, progress=None, want=None):
        for listing in self.listings:
            self.walking.set()
            if self.gate is not None:
                self.gate.wait(10)
            if cancel is not None and cancel.is_set():
                return
            if progress:
                progress(listing.path)
            files = [f for f in listing.files if want is None or want(f.name)]
            yield FolderListing(listing.path, listing.object_id, files, listing.error)


PHONE_LISTINGS = [
    FolderListing("", None, []),
    FolderListing("Internal storage", "s1", []),
    FolderListing("Internal storage/DCIM", "o-dcim", []),
    FolderListing("Internal storage/DCIM/Camera", "o-cam", [
        FileItem("20250131_142205.jpg", 300, MTIME, "o1"),
        FileItem("20250131_142205_01.jpg", 200, MTIME, "o2"),
        FileItem("20240101_080000.mp4", 5000, MTIME, "o3"),
        FileItem(".thumbdata", 99, MTIME, "o4"),
    ]),
    FolderListing("Internal storage/Download", "o-dl", [FileItem("setup.apk", 10, MTIME, "o5")]),
    FolderListing("Internal storage/DCIM/GoPro", "o-gp", [
        FileItem("GX010007.MP4", 100, MTIME, "g1"),
        FileItem("GX010007.THM", 1, MTIME, "g2"),
        FileItem("GL010007.LRV", 2, MTIME, "g3"),
    ]),
]


def phone_registry(tmp_path, phones):
    return SourceRegistry(tmp_path / "data" / "media" / "sources.json", drives=lambda: [], phones=lambda: list(phones))


@pytest.fixture
def media_tree(tmp_path):
    """
    cam/
      top.png                         10
      DCIM/100GOPRO/ GX010141.MP4 500, GX020141.MP4 400, GX010142.MP4 300,
                     GX010141.THM, GL010141.LRV, GL010142.LRV
      DCIM/Camera/   20250131_142205.jpg 30, 20250131_142205_01.jpg 20, 20240101_080000.mp4 900, notes.txt
      Docs/          readme.txt, sub/empty.txt         (no media)
    """
    root = tmp_path / "cam"
    write(root / "top.png", 10)
    gopro = root / "DCIM" / "100GOPRO"
    for name, size in (("GX010141.MP4", 500), ("GX020141.MP4", 400), ("GX010142.MP4", 300),
                       ("GX010141.THM", 7), ("GL010141.LRV", 50), ("GL010142.LRV", 40)):
        write(gopro / name, size)
    camera = root / "DCIM" / "Camera"
    for name, size in (("20250131_142205.jpg", 30), ("20250131_142205_01.jpg", 20),
                       ("20240101_080000.mp4", 900), ("notes.txt", 5)):
        write(camera / name, size)
    write(root / "Docs" / "readme.txt", 3)
    write(root / "Docs" / "sub" / "empty.txt", 1)
    return root


def index_folder(media, path) -> str:
    source = media.add_folder(str(path))
    media.start(source["id"])
    media.wait()
    status = media.status()["build"]
    assert status["state"] == "done", status
    return source["id"]


# ---------------------------------------------------------------- local
def test_local_index(media, media_tree):
    source_id = index_folder(media, media_tree)
    status = media.status()["build"]
    assert status["files"] == 7 and status["bytes"] == 10 + 1200 + 950
    assert status["source"] == source_id and status["errors"] == 0

    root = media.folder(source_id, "")
    assert root["parent"] is None and root["total_media"] == 7
    assert [f["name"] for f in root["folders"]] == ["DCIM"]  # Docs has no media
    assert [f["name"] for f in root["files"]] == ["top.png"]
    dcim = media.folder(source_id, "DCIM")
    assert [(f["name"], f["total_media"], f["total_bytes"]) for f in dcim["folders"]] == [
        ("100GOPRO", 3, 1200), ("Camera", 3, 950)]
    assert dcim["parent"] == ""

    with pytest.raises(FolderNotFoundError):
        media.folder(source_id, "Docs")

    [listed] = [s for s in media.sources() if s["id"] == source_id]
    assert listed["connected"] is True and listed["kind"] == "folder" and listed["added"] is True
    assert listed["index"]["files"] == 7 and listed["index"]["folders"] == 4
    assert not (media.base / source_id / "index.sqlite.new").exists()


def sized_folders(root):
    """a: 100 + 1000 in a/deep, D: 500, b and C: 300 each. By name: a b C D; by size: a D b C."""
    write(root / "D" / "x.jpg", 500)
    write(root / "b" / "x.jpg", 300)
    write(root / "C" / "x.jpg", 300)
    write(root / "a" / "x.jpg", 100)
    write(root / "a" / "deep" / "y.jpg", 1000)
    return root


def test_folders_by_size_only_when_sorted_by_size(media, tmp_path):
    """Largest first by total_bytes (subfolders included), ties by name; every other order keeps names."""
    source_id = index_folder(media, sized_folders(tmp_path / "sized"))
    listed = {sort: [(f["name"], f["total_bytes"]) for f in media.folder(source_id, "", sort)["folders"]]
              for sort in ("auto", "name", "oldest", "newest", "size")}
    by_name = [("a", 1100), ("b", 300), ("C", 300), ("D", 500)]
    assert listed == {"auto": by_name, "name": by_name, "oldest": by_name, "newest": by_name,
                      "size": [("a", 1100), ("D", 500), ("b", 300), ("C", 300)]}


def test_gopro_folder_with_side_files(media, media_tree):
    source_id = index_folder(media, media_tree)
    gopro = media.folder(source_id, "DCIM/100GOPRO")
    assert gopro["scheme"] == "gopro" and gopro["order"] == "gopro" and gopro["chapters_split"] is False
    files = gopro["files"]
    assert [f["name"] for f in files] == ["GX010141.MP4", "GX020141.MP4", "GX010142.MP4"]  # no THM/LRV
    assert (files[0]["thm"], files[0]["lrv"]) == ("GX010141.THM", "GL010141.LRV")
    assert (files[1]["thm"], files[1]["lrv"]) == (None, None)
    assert files[2]["lrv"] == "GL010142.LRV"
    assert (files[0]["part"], files[0]["parts"], files[1]["part"]) == (1, 2, 2)
    assert {g["key"]: g["size"] for g in gopro["groups"]} == {"GX0141": 900, "GX0142": 300}

    by_name = media.folder(source_id, "DCIM/100GOPRO", "name")
    assert [f["name"] for f in by_name["files"]] == ["GX010141.MP4", "GX010142.MP4", "GX020141.MP4"]
    assert by_name["chapters_split"] is True and by_name["sort"] == "name"


def test_samsung_folder_ignores_other_files(media, media_tree):
    source_id = index_folder(media, media_tree)
    camera = media.folder(source_id, "DCIM/Camera")
    assert camera["scheme"] == "samsung"
    assert [f["name"] for f in camera["files"]] == [
        "20240101_080000.mp4", "20250131_142205.jpg", "20250131_142205_01.jpg"]
    assert camera["files"][0]["kind"] == "video" and camera["files"][1]["kind"] == "image"
    assert camera["files"][1]["taken"] == "2025-01-31T14:22:05"
    assert all("date_unreliable" in f for f in camera["files"])


def test_system_folders_are_skipped(media, tmp_path):
    root = tmp_path / "drive"
    write(root / "$RECYCLE.BIN" / "S-1-5-21" / "$R123.jpg", 1)
    write(root / "System Volume Information" / "x.jpg", 1)
    write(root / "keep" / "a.jpg", 1)
    write(root / "hidden" / "b.jpg", 1)
    write(root / "hiddensystem" / "c.jpg", 1)
    expected = ["hidden", "hiddensystem", "keep"]
    if os.name == "nt":  # attributes only exist on Windows; set inside tmp_path only
        import ctypes

        set_attributes = ctypes.windll.kernel32.SetFileAttributesW
        assert set_attributes(str(root / "hidden"), 0x2)
        assert set_attributes(str(root / "hiddensystem"), 0x2 | 0x4)
        expected = ["hidden", "keep"]
    source_id = index_folder(media, root)
    assert [f["name"] for f in media.folder(source_id, "")["folders"]] == expected


def test_reindex_replaces_the_index(media, media_tree):
    source_id = index_folder(media, media_tree)
    write(media_tree / "new.jpg", 1)
    media.start(source_id)
    media.wait()
    assert [f["name"] for f in media.folder(source_id, "")["files"]] == ["new.jpg", "top.png"]
    assert sorted(os.listdir(media.base / source_id)) == ["index.sqlite"]


def test_index_stays_readable_when_the_folder_is_gone(media, media_tree):
    media.previews.auto = False  # previews made in the background would keep files open that are deleted here
    source_id = index_folder(media, media_tree)
    shutil.rmtree(media_tree)  # "unplugged" (inside tmp_path)
    [listed] = [s for s in media.sources() if s["id"] == source_id]
    assert listed["connected"] is False and listed["index"]["files"] == 7
    assert len(media.folder(source_id, "DCIM/Camera")["files"]) == 3
    with pytest.raises(SourceDisconnectedError):
        media.start(source_id)


def test_sources_file_is_only_in_the_data_folder(media, media_tree, tmp_path):
    before = sorted(p.relative_to(media_tree) for p in media_tree.rglob("*"))
    index_folder(media, media_tree)
    assert (tmp_path / "data" / "media" / "sources.json").exists()
    assert sorted(p.relative_to(media_tree) for p in media_tree.rglob("*")) == before


def test_adding_a_folder_twice_keeps_one_entry(media, media_tree):
    first = media.add_folder(str(media_tree))
    second = media.add_folder(str(media_tree))
    assert first["id"] == second["id"]
    assert [s["id"] for s in media.sources()] == [first["id"]]


def test_remove_folder_deletes_only_its_index(media, media_tree):
    source_id = index_folder(media, media_tree)
    media.remove_folder(source_id)
    assert not (media.base / source_id).exists()
    assert media.sources() == []
    assert (media_tree / "DCIM" / "100GOPRO" / "GX010141.MP4").exists()
    with pytest.raises(UnknownSourceError):
        media.remove_folder(source_id)


# ---------------------------------------------------------------- runs
def test_unknown_and_unindexed_sources(media, media_tree):
    with pytest.raises(UnknownSourceError):
        media.start("vol-deadbeef")
    with pytest.raises(UnknownSourceError):
        media.start("../../evil")
    with pytest.raises(UnknownSourceError):
        media.folder("dir-0123456789abcdef", "")
    source = media.add_folder(str(media_tree))
    with pytest.raises(NotIndexedError):
        media.folder(source["id"], "")


def test_cancel_keeps_the_old_index(tmp_path):
    gate = threading.Event()
    phone = FakeMtpSource(PHONE_LISTINGS)
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
    media.start(phone.id)
    media.wait()
    phone.gate = gate
    phone.walking.clear()
    phone.listings = [FolderListing("", None, [FileItem("new.jpg", 1, MTIME, "x")]), FolderListing("A", "a")]
    media.start(phone.id)
    assert phone.walking.wait(5)
    assert media.cancel() is True
    gate.set()
    media.wait()
    status = media.status()["build"]
    assert status["state"] == "cancelled"
    assert sorted(os.listdir(media.base / phone.id)) == ["index.sqlite"]
    assert len(media.folder(phone.id, "Internal storage/DCIM/Camera")["files"]) == 3
    assert media.cancel() is False


def test_second_run_is_busy(tmp_path, media_tree):
    gate = threading.Event()
    phone = FakeMtpSource(PHONE_LISTINGS, gate=gate)
    registry = phone_registry(tmp_path, [phone])
    media = MediaIndexManager(tmp_path / "data", registry)
    folder = media.add_folder(str(media_tree))
    media.start(phone.id)
    try:
        assert phone.walking.wait(5)
        assert media.status()["build"]["state"] == "running"
        with pytest.raises(MediaIndexBusyError):
            media.start(folder["id"])
        with pytest.raises(MediaIndexBusyError):
            media.start(phone.id)
        assert [s["indexing"] for s in media.sources() if s["id"] == phone.id] == [True]
    finally:
        gate.set()
        media.wait()
    assert media.status()["build"]["state"] == "done"
    media.start(folder["id"])  # free again
    media.wait()


# ---------------------------------------------------------------- MTP (fake)
def test_fake_phone_index_and_unplug(tmp_path):
    phones = []
    phone = FakeMtpSource(PHONE_LISTINGS)
    phones.append(phone)
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, phones))
    [listed] = media.sources()
    assert (listed["type"], listed["connected"], listed["index"], listed["total"]) == ("mtp", True, None, 1000)

    media.start(phone.id)
    media.wait()
    status = media.status()["build"]
    assert status["state"] == "done" and status["files"] == 4 and status["bytes"] == 5600

    camera = media.folder(phone.id, "Internal storage/DCIM/Camera")
    assert [f["name"] for f in camera["files"]] == [
        "20240101_080000.mp4", "20250131_142205.jpg", "20250131_142205_01.jpg"]
    root = media.folder(phone.id, "")
    assert root["name"] == "Fake Phone" and [f["name"] for f in root["folders"]] == ["Internal storage"]
    assert [f["name"] for f in media.folder(phone.id, "Internal storage")["folders"]] == ["DCIM"]  # no Download

    db = sqlite3.connect(media.base / phone.id / "index.sqlite")
    try:
        rows = db.execute("SELECT name, object_id, thm_object_id, lrv_object_id FROM files ORDER BY name").fetchall()
        folder_ids = dict(db.execute("SELECT path, object_id FROM folders").fetchall())
    finally:
        db.close()
    assert ("GX010007.MP4", "g1", "g2", "g3") in rows
    assert ("20250131_142205.jpg", "o1", None, None) in rows
    assert folder_ids["Internal storage/DCIM/Camera"] == "o-cam"

    phones.clear()  # unplugged
    [listed] = media.sources()
    assert listed["connected"] is False and listed["name"] == "Fake Phone" and listed["type"] == "mtp"
    assert listed["index"]["files"] == 4 and listed["total"] is None
    assert len(media.folder(phone.id, "Internal storage/DCIM/GoPro")["files"]) == 1
    with pytest.raises(SourceDisconnectedError):
        media.start(phone.id)
    with pytest.raises(ValueError):
        media.remove_folder(phone.id)  # phones cannot be removed


def test_listing_errors_are_counted(tmp_path):
    phone = FakeMtpSource([FolderListing("", None, []), FolderListing("A", "a", [], error=True)])
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
    media.start(phone.id)
    media.wait()
    assert media.status()["build"]["errors"] == 1


def test_failing_walk_reports_an_error_and_keeps_no_file(tmp_path):
    class Broken(FakeMtpSource):
        def walk(self, cancel=None, progress=None, want=None):
            yield FolderListing("")
            raise OSError("device gone")

    phone = Broken([])
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
    media.start(phone.id)
    media.wait()
    status = media.status()["build"]
    assert status["state"] == "error" and "device gone" in status["error"]
    assert not (media.base / phone.id / "index.sqlite.new").exists()
    assert not (media.base / phone.id / "index.sqlite").exists()


def test_waiting_ends_only_when_the_file_of_a_failed_run_is_gone(tmp_path, monkeypatch):
    """wait() returned as soon as the run had failed, before its file was removed (red once, locally)."""
    class Broken(FakeMtpSource):
        def walk(self, cancel=None, progress=None, want=None):
            yield FolderListing("")
            raise OSError("device gone")

    real = media_index.MediaIndexBuild.run

    def run(build):
        real(build)
        time.sleep(0.3)  # the moment between the end of the run and the removal of its file, made longer

    monkeypatch.setattr(media_index.MediaIndexBuild, "run", run)
    phone = Broken([])
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
    media.start(phone.id)
    media.wait()
    assert media.status()["build"]["state"] == "error"
    assert not (media.base / phone.id / "index.sqlite.new").exists()


def test_an_unfinished_file_that_cannot_be_removed_is_in_the_log_and_does_no_harm(tmp_path, monkeypatch, caplog):
    """Its removal failed without a word. The file never counts as an index, the next run removes it first."""
    class Breaks(FakeMtpSource):
        broken = True

        def walk(self, cancel=None, progress=None, want=None):
            if self.broken:
                yield FolderListing("")
                raise OSError("device gone")
            yield from super().walk(cancel, progress, want)

    phone = Breaks([FolderListing("", None, [FileItem("a.jpg", 10, MTIME, "o1")])])
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
    unfinished = media.base / phone.id / "index.sqlite.new"
    real = os.remove

    def remove(path):
        if os.path.abspath(path) == str(unfinished):
            raise PermissionError(13, "held by a virus scanner", str(path))
        real(path)

    monkeypatch.setattr(media_index.os, "remove", remove)
    with caplog.at_level(logging.WARNING, logger="sizeseekerweb.media_index"):
        media.start(phone.id)
        media.wait()
    assert media.status()["build"]["state"] == "error" and unfinished.exists()
    said = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and str(unfinished) in r.getMessage()]
    assert len(said) == 1 and "held by a virus scanner" in said[0], caplog.text
    assert media.indexed_ids() == [] and [s["index"] for s in media.sources()] == [None]

    monkeypatch.setattr(media_index.os, "remove", real)
    phone.broken = False
    media.start(phone.id)
    media.wait()
    assert media.status()["build"]["state"] == "done" and not unfinished.exists()
    assert media.indexed_ids() == [phone.id] and media.sources()[0]["index"]["files"] == 1


def test_the_run_of_an_app_that_ended_leaves_nothing_after_the_next_start(tmp_path, media_registry, media_tree):
    """index.sqlite.new stayed in the data folder until the next run of the source when the app ended during one."""
    data = tmp_path / "data"
    source_id = index_folder(MediaIndexManager(data, media_registry), media_tree)
    index = data / "media" / source_id / "index.sqlite"
    kept = index.read_bytes()
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p or os.getcwd() for p in sys.path))
    app = subprocess.run([sys.executable, "-c", APP_ENDS_DURING_A_RUN, str(data), source_id],
                         env=env, capture_output=True, text=True, timeout=60)
    assert app.returncode == 0, app.stderr
    assert index.with_name("index.sqlite.new").exists()  # what the run left behind

    again = MediaIndexManager(data, media_registry)
    assert not index.with_name("index.sqlite.new").exists()
    assert index.read_bytes() == kept
    assert again.indexed_ids() == [source_id] and again.sources()[0]["index"]["files"] == 7
    assert [f["name"] for f in again.folder(source_id, "")["files"]] == ["top.png"]


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows keeps an open file from being removed")
def test_an_unfinished_file_left_by_an_ended_app_that_cannot_be_removed_is_in_the_log(
        tmp_path, media_registry, media_tree, caplog):
    data = tmp_path / "data"
    source_id = index_folder(MediaIndexManager(data, media_registry), media_tree)
    unfinished = data / "media" / source_id / "index.sqlite.new"
    write(unfinished, 3)
    with caplog.at_level(logging.WARNING, logger="sizeseekerweb.media_index"):
        with open(unfinished, "rb"):  # e.g. a virus scanner
            again = MediaIndexManager(data, media_registry)
    said = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and str(unfinished) in r.getMessage()]
    assert len(said) == 1 and "WinError 32" in said[0], caplog.text
    assert unfinished.exists()
    assert again.indexed_ids() == [source_id] and again.sources()[0]["index"]["files"] == 7


def test_manager_construction_touches_nothing(tmp_path):
    MediaIndexManager(tmp_path / "data")
    assert not (tmp_path / "data").exists()


# ---------------------------------------------------------------- paths
@pytest.mark.parametrize("path,clean", [("", ""), ("DCIM", "DCIM"), ("DCIM/Camera/", "DCIM/Camera"),
                                        ("DCIM\\Camera", "DCIM/Camera")])
def test_clean_path(path, clean):
    assert clean_path(path) == clean


@pytest.mark.parametrize("path", ["..", "../x", "..\\x", "DCIM/../..", "./DCIM", "/etc", "\\Windows",
                                  "\\\\server\\share", "C:\\Windows", "C:/", "c:", "DCIM//Camera", "a\x00b"])
def test_clean_path_rejects_escapes(path):
    with pytest.raises(InvalidPathError):
        clean_path(path)
