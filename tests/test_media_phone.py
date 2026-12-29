"""Previews belong to the right file although a phone gives out new object ids, and a phone in
trouble never counts as a file without a preview. Only with fake phones."""

import sqlite3
import threading
import time
from dataclasses import replace

import pytest

from sizeseekerweb import media_preview, wpd
from sizeseekerweb.media_index import MediaIndexManager
from sizeseekerweb.media_preview import (
    DB_FILE,
    DEVICE_ERRORS,
    UNCHECKED_FAILURE,
    DeviceError,
    IndexOutdatedError,
    NoPreviewError,
    PreviewCache,
)
from sizeseekerweb.media_sources import (
    LISTING_AGE,
    FileItem,
    FolderListing,
    NotOnPhoneError,
    PhoneFiles,
    PhoneListingError,
)

from .test_media_index import MTIME, phone_registry
from .test_media_preview import (
    FAKE_TOOLS,
    SHADES,
    FakeDevice,
    FakePhone,
    FakeRunner,
    FlakyPhone,
    image_of,
    jpeg_bytes,
    previews_for,
    run_tiles,
    shade,
    transfer_files,
)

RED, GREEN, BLUE, YELLOW = (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)
CAMERA, GOPRO = "Phone/DCIM/Camera", "Phone/DCIM/GoPro"


def colour(result) -> tuple[int, int, int]:
    """The main colour of (key, JPEG), rounded."""
    img = image_of(result[1])
    return tuple(round(c / 51) * 51 for c in img.getpixel((img.width // 2, img.height // 2)))


def photo_number(result) -> int:
    """Which of the 60 photos of a FlakyPhone the tile shows."""
    img = image_of(result[1])
    pixel = img.getpixel((img.width // 2, img.height // 2))
    return min(range(60), key=lambda i: sum(abs(a - b) for a, b in zip(pixel, shade(i))))


class Phone(FakePhone):
    """Every file has its own colour and size, folders and files can take each other's ids."""

    def __init__(self):
        self.files = {  # object -> (folder, name, content, thumbnail)
            "red": (CAMERA, "red.jpg", jpeg_bytes((640, 480), RED), jpeg_bytes(color=RED)),
            "green": (CAMERA, "green.jpg", jpeg_bytes((660, 480), GREEN), jpeg_bytes(color=GREEN)),
            "blue": (CAMERA, "blue.mp4", b"b" * 5000, jpeg_bytes(color=BLUE)),
            "gopro": (GOPRO, "GX010007.MP4", b"g" * 6000, jpeg_bytes(color=BLUE)),
            "thm": (GOPRO, "GX010007.THM", jpeg_bytes((160, 120), YELLOW), None),
            "lrv": (GOPRO, "GL010007.LRV", b"l" * 700, None),
        }
        super().__init__([])
        self.update()
        self.durations = {"blue": 11.0, "gopro": 22.0}

    def update(self):
        self.contents = {name: f[2] for name, f in self.files.items()}
        self.thumbs = {name: f[3] for name, f in self.files.items()}
        self.listings = [FolderListing("", None, [])] + [
            FolderListing(folder, folder[-6:], [FileItem(f[1], len(f[2]), MTIME + i, name)
                                                for i, (name, f) in enumerate(self.files.items()) if f[0] == folder])
            for folder in (CAMERA, GOPRO)]


class Setup:
    def __init__(self, tmp_path, phone):
        self.phone, self.tmp_path = phone, tmp_path
        self.media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
        self.runner = FakeRunner(duration=30.0)
        self.received = []  # what ffmpeg got to see
        self.previews = previews_for(self.media, FAKE_TOOLS, self.run_tool)
        self.media.start(phone.id)
        self.media.wait()
        assert self.media.status()["build"]["state"] == "done"

    def run_tool(self, args, timeout):
        if args[0] == "ffmpeg":
            with open(args[args.index("-i") + 1], "rb") as f:
                self.received.append(f.read())
        return self.runner(args, timeout)

    def thumb(self, path):
        return self.previews.thumb(self.phone.id, path)

    def view(self, path):
        return self.previews.view(self.phone.id, path)

    def duration(self, path):
        key = self.previews._item(self.phone.id, path).key("media")
        return self.previews.cache.durations([key]).get(key)

    def failure(self, path, kind="thumb"):
        return self.previews.cache.failure(self.previews._item(self.phone.id, path).key(kind))

    def run(self):
        self.previews.start(self.phone.id)
        self.previews.wait()
        return self.previews.status()["run"]

    def job(self, path):
        self.received.clear()
        job = self.previews.start_frames_job(self.phone.id, path)
        self.previews.wait()
        return job.status()


@pytest.fixture
def s(tmp_path):
    return Setup(tmp_path, Phone())


SHIFTS = range(1, 10)  # 6 files and 4 folders: every one of them gets the id of every other one


# ---------------------------------------------------------------- new ids after plugging in
@pytest.mark.parametrize("shift", SHIFTS)
def test_tiles_after_plugging_in_show_the_right_file(s, shift):
    s.phone.replug(shift)
    ids = {f"{folder}/{name}": s.previews._item(s.phone.id, f"{folder}/{name}").entry["object_id"]
           for folder, name in ((CAMERA, "red.jpg"), (CAMERA, "green.jpg"), (CAMERA, "blue.mp4"), (GOPRO, "GX010007.MP4"))}
    assert all(s.phone.object(i) != i for i in ids.values())  # they exist, but are something else
    assert colour(s.thumb(f"{CAMERA}/red.jpg")) == RED
    assert colour(s.thumb(f"{CAMERA}/green.jpg")) == GREEN
    assert colour(s.thumb(f"{CAMERA}/blue.mp4")) == BLUE and s.duration(f"{CAMERA}/blue.mp4") == 11.0
    assert colour(s.thumb(f"{GOPRO}/GX010007.MP4")) == YELLOW  # the THM
    assert s.duration(f"{GOPRO}/GX010007.MP4") == 22.0


@pytest.mark.parametrize("shift", SHIFTS)
def test_a_run_after_plugging_in_shows_the_right_files(s, shift):
    s.phone.replug(shift)
    assert s.run()["made"] == 4
    tiles = [colour(s.thumb(p)) for p in (f"{CAMERA}/red.jpg", f"{CAMERA}/green.jpg", f"{CAMERA}/blue.mp4",
                                          f"{GOPRO}/GX010007.MP4")]
    assert tiles == [RED, GREEN, BLUE, YELLOW]
    assert (s.duration(f"{CAMERA}/blue.mp4"), s.duration(f"{GOPRO}/GX010007.MP4")) == (11.0, 22.0)


@pytest.mark.parametrize("shift", SHIFTS)
def test_views_and_stills_after_plugging_in_read_the_right_file(s, shift, monkeypatch):
    s.phone.replug(shift)
    assert colour(s.view(f"{CAMERA}/red.jpg")) == RED
    monkeypatch.setattr(media_preview, "MTP_IN_MEMORY", 10)  # large pictures go through a file
    assert colour(s.view(f"{CAMERA}/green.jpg")) == GREEN
    assert s.job(f"{CAMERA}/blue.mp4")["state"] == "done" and set(s.received) == {b"b" * 5000}
    assert s.previews.frames(s.phone.id, f"{GOPRO}/GX010007.MP4")["size"] == 700
    job = s.job(f"{GOPRO}/GX010007.MP4")
    assert (job["state"], job["bytes"]) == ("done", 700) and set(s.received) == {b"l" * 700}
    [kept] = transfer_files(s.media)  # the whole video stays for playing, the LRV does not
    assert kept.startswith("play-") and (s.media.base / "tmp" / kept).read_bytes() == b"b" * 5000


def test_remembered_ids_are_checked_again_after_plugging_in(s):
    for name in ("red.jpg", "blue.mp4"):
        s.phone.replug()
        s.thumb(f"{CAMERA}/{name}")  # lists and remembers the folder
    s.thumb(f"{GOPRO}/GX010007.MP4")
    s.previews.cache.clear()
    s.phone.replug()
    assert colour(s.thumb(f"{GOPRO}/GX010007.MP4")) == YELLOW
    assert colour(s.view(f"{CAMERA}/green.jpg")) == GREEN
    assert s.job(f"{GOPRO}/GX010007.MP4")["state"] == "done" and set(s.received) == {b"l" * 700}


def test_plugged_in_between_asking_and_transferring(s, monkeypatch):
    real = s.previews._check_space
    monkeypatch.setattr(s.previews, "_check_space", lambda size: s.phone.replug() or real(size))
    assert s.job(f"{GOPRO}/GX010007.MP4")["state"] == "done" and set(s.received) == {b"l" * 700}


def test_plugged_in_during_a_run(tmp_path):
    phone = FlakyPhone(replug_at=10)
    previews, run = run_tiles(tmp_path, phone)
    assert (run["state"], run["made"], run["errors"]) == ("done", 60, 0)
    assert [photo_number(previews.thumb(phone.id, f"DCIM/p{i:02}.jpg")) for i in range(60)] == list(range(60))
    assert phone.listed.count("d") == 2  # once per plugging in, not once per file
    assert len(phone.calls) == 61


def test_an_id_that_still_fits_saves_the_listing(s):
    assert colour(s.thumb(f"{CAMERA}/red.jpg")) == RED and colour(s.view(f"{CAMERA}/green.jpg")) == GREEN
    assert s.phone.listed == []


def test_names_are_compared_as_they_are_in_the_index(tmp_path):
    phone = Phone()
    phone.files["red"] = (CAMERA, "a_b_c.jpg", *phone.files["red"][2:])
    phone.original_names["red"] = "a/b\\c.jpg"
    phone.update()
    s = Setup(tmp_path, phone)
    assert colour(s.view(f"{CAMERA}/a_b_c.jpg")) == RED and phone.listed == []
    phone.replug()
    assert colour(s.thumb(f"{CAMERA}/a_b_c.jpg")) == RED


# ---------------------------------------------------------------- changed on the phone
def outdated(s, path):
    for call in (s.thumb, s.view):
        with pytest.raises(IndexOutdatedError):
            call(path)
    assert s.failure(path) is None and s.failure(path, "view") is None
    assert list(s.previews.cache.keys()) == [] and s.duration(path) is None


@pytest.mark.parametrize("plugged_in", [False, True])
def test_a_replaced_file_gives_no_preview(s, plugged_in):
    s.phone.files["red"] = (CAMERA, "red.jpg", jpeg_bytes((800, 800), BLUE), jpeg_bytes(color=BLUE))
    s.phone.update()
    if plugged_in:
        s.phone.replug()
    outdated(s, f"{CAMERA}/red.jpg")
    run = s.run()
    assert (run["state"], run["made"], run["errors"], run["no_preview"]) == ("done", 3, 1, 0)
    s.media.start(s.phone.id)
    s.media.wait()
    assert colour(s.thumb(f"{CAMERA}/red.jpg")) == BLUE


def test_a_replaced_file_with_the_same_size_has_another_date(s):
    camera = s.phone.listings[1]
    s.phone.listings = [s.phone.listings[0], replace(camera, files=[
        replace(f, mtime=f.mtime + 60) if f.object_id == "red" else f for f in camera.files]), s.phone.listings[2]]
    outdated(s, f"{CAMERA}/red.jpg")


@pytest.mark.parametrize("plugged_in", [False, True])
def test_a_deleted_file_gives_no_preview(s, plugged_in):
    del s.phone.files["red"]
    s.phone.update()
    if plugged_in:
        s.phone.replug()
    outdated(s, f"{CAMERA}/red.jpg")


def test_a_deleted_or_replaced_video_is_not_transferred(s):
    s.phone.files["gopro"] = (GOPRO, "GX010007.MP4", b"other", None)
    del s.phone.files["blue"]
    s.phone.update()
    with pytest.raises(IndexOutdatedError):
        s.previews.frames(s.phone.id, f"{GOPRO}/GX010007.MP4")  # not the LRV of another recording
    job = s.job(f"{CAMERA}/blue.mp4")
    assert (job["state"], job["error"]) == ("error", "file_missing") and s.received == []  # blue.mp4 was deleted
    assert transfer_files(s.media) == []


def test_deleted_side_files(s):
    del s.phone.files["thm"], s.phone.files["lrv"]
    s.phone.update()
    s.phone.replug()
    assert colour(s.thumb(f"{GOPRO}/GX010007.MP4")) == BLUE  # the device's own thumbnail
    assert s.job(f"{GOPRO}/GX010007.MP4")["state"] == "done" and set(s.received) == {b"g" * 6000}


def test_many_deleted_files_do_not_end_the_run_and_cost_one_listing(tmp_path):
    phone = FlakyPhone()
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
    previews = previews_for(media)
    media.start(phone.id)
    media.wait()
    folder = phone.listings[1]
    phone.listings = [phone.listings[0], replace(folder, files=folder.files[:3] + folder.files[50:])]
    previews.start(phone.id)
    previews.wait()
    run = previews.status()["run"]
    assert (run["state"], run["done"], run["made"], run["errors"], run["no_preview"]) == ("done", 60, 13, 47, 0)
    assert phone.listed.count("d") == 1 and previews.cache.failures() == set()


# ---------------------------------------------------------------- listings
def big_phone(count=3000):
    phone = FakePhone([
        FolderListing("", None, []),
        FolderListing("S/DCIM/Big", "big", [FileItem(f"b{i:04}.jpg", 1000 + i, MTIME, f"b{i:04}") for i in range(count)]),
        FolderListing("S/DCIM/Done", "done", [FileItem(f"d{i}.jpg", 50 + i, MTIME, f"d{i}") for i in range(3)]),
    ])
    phone.thumbs = {name: SHADES["p00"] for name in phone.tree}
    return phone


def test_a_run_lists_every_folder_once_and_complete_ones_never(tmp_path, monkeypatch):
    phone = big_phone()
    s = Setup(tmp_path, phone)
    for i in range(3):
        s.thumb(f"S/DCIM/Done/d{i}.jpg")
    assert phone.listed == []
    phone.replug(7)
    monkeypatch.setattr(media_preview.PreviewCache, "store",
                        lambda self, key, render, name: (self.ensure(), self.path(key).write_bytes(SHADES["p00"])))
    run = s.run()
    assert (run["state"], run["made"], run["done"]) == ("done", 3000, 3003)
    assert phone.listed == [wpd.ROOT, "folder S", "folder S/DCIM", "big"]


def entry(phone, path):
    for listing in phone.listings:
        for f in listing.files:
            if f"{listing.path}/{f.name}" == path:
                return path, f.size, f.mtime


def test_same_names_are_told_apart_by_size_and_date():
    phone = FakePhone([
        FolderListing("", None, []),
        FolderListing("S/A", "a1", [FileItem("x.jpg", 10, MTIME, "x1"), FileItem("x.jpg", 10, MTIME + 5, "x2"),
                                    FileItem("x.jpg", 11, MTIME, "x3"), FileItem("v.mp4", 5, MTIME, "v1"),
                                    FileItem("v.thm", 1, MTIME, "t1")]),
        FolderListing("S/A", "a2", [FileItem("x.jpg", 12, MTIME, "x4"), FileItem("v.mp4", 6, MTIME, "v2"),
                                    FileItem("v.thm", 1, MTIME, "t2"), FileItem("w.thm", 1, MTIME, "t3"),
                                    FileItem("w.thm", 2, MTIME, "t4")]),
    ])
    phone.replug(3)
    files, dev = PhoneFiles(), FakeDevice(phone)

    def find(size, modified):
        return phone.object(files.find(dev, "S/A/x.jpg", size, modified).id)

    assert [find(10, MTIME), find(10, MTIME + 5), find(11, MTIME), find(12, None)] == ["x1", "x2", "x3", "x4"]
    for size, modified in ((10, MTIME + 1), (13, MTIME)):
        with pytest.raises(NotOnPhoneError, match="file_changed"):
            files.find(dev, "S/A/x.jpg", size, modified)
    # side files are taken from the folder of their video, and only if there is no doubt
    assert phone.object(files.beside(dev, "S/A/v.mp4", 5, MTIME, "v.thm").id) == "t1"
    assert phone.object(files.beside(dev, "S/A/v.mp4", 6, MTIME, "v.thm").id) == "t2"
    assert files.beside(dev, "S/A/v.mp4", 6, MTIME, "w.thm") is None
    assert files.beside(dev, "S/A/v.mp4", 5, MTIME, "w.thm") is None
    assert phone.listed == [wpd.ROOT, "folder S", "a1", "a2"]


def test_same_names_in_a_run(tmp_path):
    phone = FakePhone([FolderListing("", None, []), FolderListing("S", "s", [
        FileItem("x.jpg", 10, MTIME, "x1"), FileItem("x.jpg", 11, MTIME, "x2")])])
    phone.thumbs = {"x1": jpeg_bytes(color=RED), "x2": jpeg_bytes(color=GREEN)}
    s = Setup(tmp_path, phone)
    phone.replug()
    assert s.run()["made"] == 2
    tiles = {e["size"]: s.previews.cache.get(media_preview.Item(phone.id, e).key("thumb"))
             for e in s.media.media_files(phone.id)}
    assert colour((None, tiles[10])) == RED and colour((None, tiles[11])) == GREEN


def test_a_missing_file_is_looked_for_again_after_a_while():
    phone = big_phone(5)
    now = [0.0]
    files, dev = PhoneFiles(lambda: now[0]), FakeDevice(phone)
    files.find(dev, *entry(phone, "S/DCIM/Big/b0000.jpg"))
    for _ in range(3):
        with pytest.raises(NotOnPhoneError, match="file_missing"):
            files.find(dev, "S/DCIM/Big/new.jpg", 7, MTIME)
    assert phone.listed.count("big") == 1
    folder = phone.listings[1]
    phone.listings = [phone.listings[0], replace(folder, files=[*folder.files, FileItem("new.jpg", 7, MTIME, "new")])]
    now[0] += LISTING_AGE + 1
    assert files.find(dev, "S/DCIM/Big/new.jpg", 7, MTIME).id == "new" and phone.listed.count("big") == 2


def test_folders_on_the_way_are_looked_up_again_in_another_session():
    phone = FakePhone([
        FolderListing("", None, []),
        FolderListing("S/A", "a", [FileItem("x.jpg", 1, MTIME, "ax")]),
        FolderListing("S/B", "b", [FileItem("x.jpg", 2, MTIME, "bx")]),
        FolderListing("S/C", "c", [FileItem("y.jpg", 3, MTIME, "cy")]),
    ])
    files = PhoneFiles()
    files.find(FakeDevice(phone), "S/A/x.jpg", 1, MTIME)
    for shift in range(1, 6):
        phone.replug(shift)  # the remembered id of S/B is another folder or a file now
        assert phone.object(files.find(FakeDevice(phone), "S/B/x.jpg", 2, MTIME).id) == "bx"
        files._folders.pop("S/B")


def test_an_incomplete_listing_says_nothing_about_a_file(monkeypatch):
    phone = big_phone(5)
    files, dev = PhoneFiles(), FakeDevice(phone)
    real = FakeDevice.object_info

    def object_info(self, object_id):
        if object_id in hidden:
            raise OSError("not readable")
        return real(self, object_id)

    monkeypatch.setattr(FakeDevice, "object_info", object_info)
    for hidden in ({"b0001"}, {"big"}, {"folder S"}):
        files = PhoneFiles()
        with pytest.raises(PhoneListingError):
            files.find(dev, *entry(phone, "S/DCIM/Big/b0001.jpg"))
    hidden = {"b0001", "done"}
    files = PhoneFiles()
    assert files.find(dev, *entry(phone, "S/DCIM/Big/b0002.jpg")).id == "b0002"


# ---------------------------------------------------------------- whose fault is it?
def failures(previews) -> dict[str, str]:
    path = previews.cache.folder / DB_FILE
    if not path.exists():
        return {}
    db = sqlite3.connect(path)
    try:
        return dict(db.execute("SELECT key, reason FROM failures"))
    finally:
        db.close()


def test_a_phone_that_stops_delivering_ends_the_run_early(tmp_path):
    phone = FlakyPhone(dead_at=7)
    previews, run = run_tiles(tmp_path, phone)
    assert (run["state"], run["error"]) == ("error", "device_error")
    assert (run["done"], run["made"], run["errors"], run["no_preview"]) == (7 + DEVICE_ERRORS, 7, DEVICE_ERRORS, 0)
    assert failures(previews) == {}
    phone.dead = False
    previews.start(phone.id)
    previews.wait()
    run = previews.status()["run"]
    assert (run["state"], run["made"], run["errors"], run["no_preview"]) == ("done", 53, 0, 0)
    assert photo_number(previews.thumb(phone.id, "DCIM/p07.jpg")) == 7


def test_a_phone_that_never_delivers_anything(tmp_path):
    phone = FlakyPhone()
    phone.dead = True
    previews, run = run_tiles(tmp_path, phone)
    assert (run["error"], run["done"], run["made"]) == ("device_error", DEVICE_ERRORS, 0) and failures(previews) == {}
    assert phone.listed.count("d") == 1
    with pytest.raises(DeviceError):
        previews.thumb(phone.id, "DCIM/p00.jpg")
    assert failures(previews) == {}


def test_single_files_without_a_thumbnail_are_remembered(tmp_path):
    phone = FlakyPhone(broken=[4, 30])
    previews, run = run_tiles(tmp_path, phone)
    assert (run["state"], run["made"], run["errors"], run["no_preview"]) == ("done", 58, 2, 2)
    assert set(failures(previews).values()) == {media_preview.UNREADABLE_THUMBNAIL} != {UNCHECKED_FAILURE}
    phone.calls.clear()
    phone.listed.clear()
    previews.start(phone.id)
    previews.wait()
    run = previews.status()["run"]
    assert (run["state"], run["errors"], run["no_preview"]) == ("done", 0, 2) and phone.calls == phone.listed == []


def test_files_without_a_thumbnail_at_the_very_beginning(tmp_path):
    """None was delivered yet: the run looks for a file that shows that the phone works."""
    phone = FlakyPhone(broken=range(30))
    previews, run = run_tiles(tmp_path, phone)
    assert (run["state"], run["done"], run["made"], run["no_preview"]) == ("done", 60, 30, 30)
    assert phone.listed.count("d") == 1


def test_only_files_without_a_thumbnail_are_left(tmp_path):
    """All others have a tile: one of these shows that the phone works."""
    phone = FlakyPhone(broken=range(30, 60))
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
    previews = previews_for(media)
    media.start(phone.id)
    media.wait()
    for i in range(30):
        previews.thumb(phone.id, f"DCIM/p{i:02}.jpg")
    restarted = previews_for(media)
    restarted.start(phone.id)
    restarted.wait()
    run = restarted.status()["run"]
    assert (run["state"], run["made"], run["no_preview"]) == ("done", 0, 30)


def test_a_single_request_needs_a_file_that_was_delivered(tmp_path):
    phone = FlakyPhone(broken=[1])
    s = Setup(tmp_path, phone)
    with pytest.raises(DeviceError):
        s.thumb("DCIM/p01.jpg")
    assert s.failure("DCIM/p01.jpg") is None
    s.thumb("DCIM/p00.jpg")
    with pytest.raises(NoPreviewError):
        s.thumb("DCIM/p01.jpg")
    assert s.failure("DCIM/p01.jpg") == media_preview.UNREADABLE_THUMBNAIL


def test_the_counter_check_uses_the_right_file_after_plugging_in(tmp_path):
    phone = FlakyPhone(broken=[1])
    s = Setup(tmp_path, phone)
    s.thumb("DCIM/p00.jpg")
    phone.replug()
    phone.calls.clear()
    with pytest.raises(NoPreviewError):
        s.thumb("DCIM/p01.jpg")
    assert {name for _call, name in phone.calls} == {"p00", "p01"}


def test_a_phone_that_recovers_during_the_counter_check(tmp_path, monkeypatch):
    phone = FlakyPhone()
    s = Setup(tmp_path, phone)
    s.thumb("DCIM/p00.jpg")
    real = s.previews._delivers

    def delivers(*args):
        phone.dead = False
        return real(*args)

    monkeypatch.setattr(s.previews, "_delivers", delivers)
    phone.dead = True
    assert photo_number(s.thumb("DCIM/p01.jpg")) == 1


def test_a_deleted_witness_is_replaced(tmp_path):
    phone = FlakyPhone(broken=[1])
    s = Setup(tmp_path, phone)
    s.thumb("DCIM/p00.jpg")
    folder = phone.listings[1]
    phone.listings = [phone.listings[0], replace(folder, files=folder.files[1:])]
    with pytest.raises(DeviceError):
        s.thumb("DCIM/p01.jpg")
    s.thumb("DCIM/p02.jpg")
    with pytest.raises(NoPreviewError):
        s.thumb("DCIM/p01.jpg")


def test_no_thumbnail_resource_is_remembered_at_once(s):
    s.phone.thumbs["red"] = None
    s.phone.replug()
    with pytest.raises(NoPreviewError):
        s.thumb(f"{CAMERA}/red.jpg")
    assert s.failure(f"{CAMERA}/red.jpg") == "device has no thumbnail"


@pytest.mark.parametrize("data", [b"", b"no picture"])
def test_an_empty_or_broken_thumbnail_needs_the_counter_check(s, data):
    s.phone.thumbs["red"] = data
    with pytest.raises(DeviceError):
        s.thumb(f"{CAMERA}/red.jpg")
    assert s.failure(f"{CAMERA}/red.jpg") is None
    s.thumb(f"{CAMERA}/green.jpg")
    with pytest.raises(NoPreviewError):
        s.thumb(f"{CAMERA}/red.jpg")


def test_an_unreadable_thm_is_no_reason_to_give_up_the_file(s):
    s.phone.thumbs["gopro"] = None
    s.phone.fail_at = 0  # reading files fails, for now
    path = f"{GOPRO}/GX010007.MP4"
    with pytest.raises(DeviceError):
        s.thumb(path)
    assert s.failure(path) is None and s.duration(path) == 22.0
    s.phone.fail_at = None
    assert colour(s.thumb(path)) == YELLOW


def test_a_view_that_breaks_off_is_not_remembered(s):
    whole = s.phone.contents["red"]
    s.phone.contents["red"] = whole[:200]
    with pytest.raises(DeviceError):
        s.view(f"{CAMERA}/red.jpg")
    s.phone.contents["red"] = whole
    assert colour(s.view(f"{CAMERA}/red.jpg")) == RED


def test_a_large_folder_does_not_block_the_status(s, monkeypatch):
    """Looking up the LRV can take long on a phone: the manager stays usable meanwhile."""
    gate, listing = threading.Event(), threading.Event()
    real = FakeDevice.children

    def children(self, object_id):
        listing.set()
        gate.wait(10)
        return real(self, object_id)

    monkeypatch.setattr(FakeDevice, "children", children)
    worker = threading.Thread(target=s.previews.start_frames_job, args=(s.phone.id, f"{GOPRO}/GX010007.MP4"))
    worker.start()
    try:
        assert listing.wait(5)
        assert s.previews._lock.acquire(timeout=1)
        s.previews._lock.release()
    finally:
        gate.set()
        worker.join()
        s.previews.wait()


# ---------------------------------------------------------------- failures recorded by earlier versions
def test_unchecked_failures_are_tried_again_others_are_not(tmp_path):
    phone = FlakyPhone()
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
    old = previews_for(media)
    media.start(phone.id)
    media.wait()
    keys = [old._item(phone.id, f"DCIM/p{i:02}.jpg").key("thumb") for i in range(60)]
    tile = old.thumb(phone.id, "DCIM/p00.jpg")
    for i, key in enumerate(keys[1:], 1):
        old.cache.set_failure(key, UNCHECKED_FAILURE if i < 50 else "device has no thumbnail")
    old.cache.set_failure("other", "unsupported_format")
    old.cache.set_duration("k", 3.0)

    updated = previews_for(media)  # the next start
    assert updated.resume() == [phone.id]
    updated.wait()
    run = updated.status()["run"]
    assert (run["state"], run["made"], run["errors"], run["no_preview"]) == ("done", 49, 0, 10)
    assert failures(updated) == {**{key: "device has no thumbnail" for key in keys[50:]}, "other": "unsupported_format"}
    assert updated.thumb(phone.id, "DCIM/p00.jpg") == tile and updated.cache.durations(["k"]) == {"k": 3.0}


def test_forgetting_unchecked_failures_is_fast_and_needs_no_database(tmp_path):
    cache = PreviewCache(tmp_path / "cache")
    assert cache.failures() == set() and not cache.folder.exists()
    cache.set_failure("x", "y")
    with sqlite3.connect(cache.folder / DB_FILE) as db:
        db.executemany("INSERT INTO failures VALUES (?, ?)", ((f"{i:040}", UNCHECKED_FAILURE) for i in range(30_000)))
    db.close()
    started = time.perf_counter()
    cache = PreviewCache(tmp_path / "cache")
    assert time.perf_counter() - started < 0.05 and len(failures_of(cache)) == 30_001  # the start itself does nothing
    started = time.perf_counter()
    assert cache.failures() == {"x"}
    assert time.perf_counter() - started < 2


def failures_of(cache) -> list:
    db = sqlite3.connect(cache.folder / DB_FILE)
    try:
        return db.execute("SELECT key FROM failures").fetchall()
    finally:
        db.close()


def test_a_database_in_use_does_not_break_the_previews(tmp_path, monkeypatch):
    cache = PreviewCache(tmp_path / "cache")
    cache.set_failure("x", UNCHECKED_FAILURE)
    real = sqlite3.connect
    monkeypatch.setattr(media_preview.sqlite3, "connect", lambda path, timeout: real(path, timeout=0.05))
    other = real(cache.folder / DB_FILE, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        assert PreviewCache(tmp_path / "cache").failures() == {"x"}
    finally:
        other.close()
    assert PreviewCache(tmp_path / "cache").failures() == set()
