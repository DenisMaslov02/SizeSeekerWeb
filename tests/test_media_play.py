"""Watching videos: in the page, from a phone after one transfer, and in the default program of Windows.

``os.startfile`` is replaced in every test here: nothing is ever really opened.
"""

import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from sizeseekerweb import media_preview, system, wpd
from sizeseekerweb.app import create_app
from sizeseekerweb.media_api import VIDEO_TYPES
from sizeseekerweb.media_index import SourceDisconnectedError
from sizeseekerweb.media_names import MEDIA_VIDEO_EXTENSIONS
from sizeseekerweb.media_preview import (
    FRAME_COUNT,
    MTP_BYTES_PER_SECOND,
    SPACE_RESERVE,
    FfmpegMissingError,
    FramesJobBusyError,
    InsufficientSpaceError,
    NotCachedError,
    NotTransferredError,
    Tools,
    WrongKindError,
)
from sizeseekerweb.media_sources import LocalSource

from .conftest import BASE_URL, PORT, WRITE_HEADERS
from .test_media_api import TRAVERSAL, add_and_index
from .test_media_phone import CAMERA, GOPRO, Phone, Setup
from .test_media_preview import gallery, jpeg_bytes, previews_for, put, snapshot, transfer_files  # noqa: F401
from .test_network_paths import NETWORK_PATHS, NOT_ON_A_DRIVE, disk, indexed, move_to_network  # noqa: F401

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows paths")
GX, PHOTO = f"{GOPRO}/GX010007.MP4", f"{CAMERA}/red.jpg"
VIDEOS = [f"{CAMERA}/v{i}.mp4" for i in range(4)]


@pytest.fixture(autouse=True)
def started(monkeypatch):
    """What would have been opened."""
    calls = []
    monkeypatch.setattr(os, "startfile", lambda *args, **kwargs: calls.append((*args, *kwargs.items())), raising=False)
    return calls


# ---------------------------------------------------------------- system.open_video
@windows_only
@pytest.mark.parametrize("ext", sorted(MEDIA_VIDEO_EXTENSIONS) + [".MP4"])
def test_open_video_starts_the_default_program_once(tmp_path, started, ext):
    video = put(tmp_path / f"a b{ext}", b"v")
    system.open_video(str(video))
    assert started == [(str(video),)]  # no other verb, no arguments


@windows_only
@pytest.mark.parametrize("name", ["x.exe", "x.bat", "x.cmd", "x.lnk", "x.url", "x.mp4.exe", "x.jpg", "x.html", "mp4",
                                  "x.mp4.lnk", "x.lrv"])
def test_open_video_refuses_everything_that_is_no_video(tmp_path, started, name):
    path = put(tmp_path / name, b"v")
    with pytest.raises(system.PathError) as caught:
        system.open_video(str(path))
    assert caught.value.code == "wrong_kind" and started == []


@windows_only
def test_open_video_checks_the_file_that_would_be_opened(tmp_path, started):
    put(tmp_path / "x.exe", b"v")
    (tmp_path / "folder.mp4").mkdir()
    with pytest.raises(system.PathError):
        system.open_video(str(tmp_path / "folder.mp4" / ".." / "x.exe"))
    for path in (tmp_path / "folder.mp4", tmp_path / "missing.mp4", f"{tmp_path}\\x.exe\0.mp4"):
        with pytest.raises(FileNotFoundError):
            system.open_video(str(path))
    assert started == []


@windows_only
def test_open_video_refuses_data_streams(tmp_path, started):
    program = put(tmp_path / "x.exe", b"v")
    stream = f"{program}:y.mp4"
    try:
        with open(stream, "wb") as f:
            f.write(b"v")
    except OSError:  # not NTFS: refused by the spelling alone anyway
        pass
    for path in (stream, f"{program}::$DATA", f"{program}:y.mp4:$DATA"):
        with pytest.raises(system.PathError) as caught:
            system.open_video(path)
        assert caught.value.code == "invalid_path"
    assert started == []


@windows_only
@pytest.mark.parametrize("path", NETWORK_PATHS + NOT_ON_A_DRIVE + ["x.mp4", "..\\x.mp4", "C:x.mp4", ""])
def test_open_video_never_looks_at_network_paths(disk, started, path):  # noqa: F811
    for spelling in (path, f"{path}\\x.mp4" if path else path):
        with pytest.raises(system.PathError):
            system.open_video(spelling)
    assert disk == [] and started == []


def test_open_video_is_for_windows_only(tmp_path, started, monkeypatch):
    video = put(tmp_path / "a.mp4", b"v")
    monkeypatch.setattr(system.sys, "platform", "linux")
    with pytest.raises(NotImplementedError):
        system.open_video(str(video))
    assert started == []


# ---------------------------------------------------------------- videos of a phone
def content(i: int) -> bytes:
    return bytes([65 + i]) * (5000 + 100 * i)


class VideoPhone(Phone):
    """Four videos more than a Phone."""

    def update(self):
        for i in range(4):
            self.files.setdefault(f"v{i}", (CAMERA, f"v{i}.mp4", content(i), jpeg_bytes()))
        super().update()


class Player(Setup):
    def start(self, path):
        return self.previews.start_play_job(self.phone.id, path)

    def play(self, path) -> dict:
        self.received.clear()
        job = self.start(path)
        self.previews.wait()
        return job.status()

    def file(self, path) -> Path:
        return Path(self.previews.video_file(self.phone.id, path))

    def info(self, path) -> dict:
        return self.previews.play_info(self.phone.id, path)

    def ready(self) -> list[int]:
        return [i for i, path in enumerate(VIDEOS) if self.info(path)["ready"]]

    def stills(self, path) -> bool:
        return self.previews._frames_cached(self.previews._item(self.phone.id, path))

    def reads(self) -> list[str]:
        return [name for call, name in self.phone.calls if call == "read"]

    def files(self) -> list[str]:
        return transfer_files(self.media)

    def unplug(self):
        self.media.provider._phones = lambda: []
        self.previews._sources = (-1e9, {})

    def restart(self):
        self.previews = previews_for(self.media, self.previews.tools, self.run_tool)


@pytest.fixture
def s(tmp_path):
    setup = Player(tmp_path, VideoPhone())
    yield setup
    if setup.phone.read_gate is not None:
        setup.phone.read_gate.set()
    setup.previews.cancel_frames_job()
    setup.previews.wait()


def test_a_phone_video_is_transferred_whole_and_once(s, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(s.phone, "open", lambda: pytest.fail("asking must not open the phone"))
        assert s.info(GX) == {"path": GX, "ready": False, "needs_transfer": True, "size": 6000,
                              "estimated_seconds": round(6000 / MTP_BYTES_PER_SECOND, 1)}
        with pytest.raises(NotTransferredError):
            s.file(GX)
    status = s.play(GX)
    assert (status["state"], status["error"], status["bytes"], status["total"]) == ("done", None, 6000, 6000)
    assert status["play"] is True and status["playable"] is True
    assert s.reads() == ["gopro"]  # not the LRV
    [name] = s.files()
    assert name == f"play-{s.previews._item(s.phone.id, GX).key('play')}.mp4"
    assert s.file(GX) == s.media.base / "tmp" / name and s.file(GX).read_bytes() == b"g" * 6000
    assert s.info(GX) == {"path": GX, "ready": True, "needs_transfer": False, "size": 6000, "estimated_seconds": None}
    assert s.received == [b"g" * 6000] * FRAME_COUNT and s.previews.frames(s.phone.id, GX)["available"] is True
    s.phone.calls.clear()
    assert s.start(GX) is None and s.info(GX)["ready"] is True and s.phone.calls == []


@pytest.mark.parametrize("shift", range(1, 8))
def test_the_right_video_after_plugging_in(s, shift):
    s.phone.replug(shift)
    for path, data in ((GX, b"g" * 6000), (VIDEOS[2], content(2))):
        assert s.play(path)["state"] == "done" and s.file(path).read_bytes() == data
        assert set(s.received) == {data}


@pytest.mark.parametrize("play", [True, False])
@pytest.mark.parametrize("change", [lambda data: data[:-1], lambda data: data[:1024], lambda data: b"",
                                    lambda data: data + b"x"])
def test_an_incomplete_transfer_is_an_error_and_leaves_nothing(s, change, play):
    s.phone.contents["v0"] = change(content(0))  # the phone still says it has the whole size
    status = s.play(VIDEOS[0]) if play else s.job(VIDEOS[0])
    assert (status["state"], status["error"], status["playable"]) == ("error", "device_error", False)
    assert s.files() == [] and s.received == [] and s.info(VIDEOS[0])["ready"] is False
    with pytest.raises(NotTransferredError):
        s.file(VIDEOS[0])


def test_a_transfer_that_breaks_off_leaves_nothing(s):
    s.phone.fail_at = 2048
    status = s.play(VIDEOS[0])
    assert (status["state"], status["error"]) == ("error", "device_error") and s.files() == []


def test_a_changed_video_is_not_transferred(s):
    s.phone.files["v0"] = (CAMERA, "v0.mp4", b"other", None)
    s.phone.update()
    status = s.play(VIDEOS[0])
    assert (status["state"], status["error"]) == ("error", "index_outdated") and s.files() == [] and s.reads() == []


def test_cancelling_the_transfer_leaves_nothing(s):
    s.phone.read_gate = threading.Event()
    job = s.start(VIDEOS[0])
    assert s.phone.reading.wait(5)
    [name] = s.files()
    assert name.startswith("transfer-")
    status = job.status()
    assert (status["state"], status["play"], status["playable"]) == ("transferring", True, False)
    assert s.info(VIDEOS[0])["ready"] is False
    assert s.previews.cancel_frames_job() is True
    s.phone.read_gate.set()
    s.previews.wait()
    assert (job.status()["state"], job.status()["playable"]) == ("cancelled", False)
    assert s.files() == [] and s.received == []


def test_playable_before_the_stills_are_done_and_after_cancelling_them(s):
    s.runner.gate = threading.Event()
    job = s.start(VIDEOS[0])
    try:
        assert s.runner.started.wait(5)
        assert (job.status()["state"], job.status()["playable"]) == ("rendering", True)
        assert s.info(VIDEOS[0])["ready"] is True and s.file(VIDEOS[0]).read_bytes() == content(0)
        assert s.start(VIDEOS[0]) is None
        s.previews.cancel_frames_job()
    finally:
        s.runner.gate.set()
        s.previews.wait()
    assert (job.status()["state"], job.status()["playable"]) == ("cancelled", True)
    assert s.info(VIDEOS[0])["ready"] is True and not s.stills(VIDEOS[0])


def test_playing_works_without_ffmpeg(s, caplog):
    s.previews._tools = Tools()
    status = s.play(GX)
    assert (status["state"], status["error"], status["playable"]) == ("done", None, True)
    assert s.file(GX).read_bytes() == b"g" * 6000 and "ffmpeg_missing" in caplog.text
    with pytest.raises(FfmpegMissingError):
        s.previews.frames(s.phone.id, GX)
    with pytest.raises(FfmpegMissingError):
        s.previews.start_frames_job(s.phone.id, GX)


def test_failed_stills_are_only_an_error_if_they_were_asked_for(s, caplog):
    s.runner.returncode = 1
    status = s.play(VIDEOS[0])
    assert (status["state"], status["error"], status["playable"]) == ("done", None, True)
    assert VIDEOS[0] in caplog.text
    status = s.job(VIDEOS[1])
    assert (status["state"], status["error"], status["playable"]) == ("error", "ffmpeg exit 1", True)
    assert s.ready() == [0, 1]


def test_a_transfer_for_stills_can_be_watched_unless_it_was_the_lrv(s):
    status = s.job(VIDEOS[0])
    assert (status["state"], status["play"], status["playable"]) == ("done", True, True)
    assert s.file(VIDEOS[0]).read_bytes() == content(0)
    status = s.job(GX)
    assert (status["state"], status["play"], status["playable"]) == ("done", False, False)
    assert s.reads() == ["v0", "lrv"] and len(s.files()) == 1 and s.info(GX)["ready"] is False


@pytest.mark.parametrize("ask", ["frames", "job"])
def test_missing_stills_are_made_from_the_transferred_video(s, ask):
    s.previews._tools = Tools()
    s.play(GX)
    s.previews._tools = media_preview.Tools("ffmpeg", "ffprobe")
    s.phone.calls.clear()
    s.unplug()
    assert s.info(GX)["ready"] is True and s.start(GX) is None
    if ask == "frames":
        info = s.previews.frames(s.phone.id, GX)
        assert (info["available"], info["needs_transfer"], info["duration"]) == (True, False, 30.0)
    else:
        status = s.job(GX)
        assert (status["state"], status["bytes"], status["total"], status["play"]) == ("done", 6000, 6000, True)
    assert set(s.received) == {b"g" * 6000} and s.phone.calls == [] and s.stills(GX)
    assert s.file(GX).read_bytes() == b"g" * 6000


def test_the_transferred_video_vanishes_before_the_stills_are_made(s, monkeypatch):
    s.previews._tools = Tools()
    s.play(GX)
    s.previews._tools = media_preview.Tools("ffmpeg", "ffprobe")
    start = s.previews._start_job
    monkeypatch.setattr(s.previews, "_start_job", lambda job: s.previews.cache.trim(0) or start(job))
    status = s.job(GX)
    assert (status["state"], status["error"], status["playable"]) == ("error", "source_disconnected", False)


def test_an_unplugged_phone(s):
    s.unplug()
    for ask in (s.info, s.start):
        with pytest.raises(SourceDisconnectedError):
            ask(VIDEOS[0])
    with pytest.raises(NotTransferredError):
        s.file(VIDEOS[0])
    with pytest.raises(NotCachedError):
        s.previews.frames(s.phone.id, VIDEOS[0])
    assert s.previews.job is None


def test_only_videos_can_be_played(s, monkeypatch, started):
    calls = (s.info, s.start, s.file, lambda path: s.previews.open_video(s.phone.id, path))
    for call in calls:
        with pytest.raises(WrongKindError):
            call(PHOTO)
    monkeypatch.setattr(media_preview, "MEDIA_VIDEO_EXTENSIONS", frozenset({".mov"}))  # whatever the index says
    for call in calls:
        with pytest.raises(WrongKindError):
            call(VIDEOS[0])
    status = s.job(VIDEOS[0])  # stills are possible, but nothing to play is left behind
    assert (status["state"], status["play"], status["playable"]) == ("done", False, False) and s.files() == []
    assert started == []


# ---------------------------------------------------------------- one transfer at a time
def test_asking_again_gives_the_running_transfer(s):
    s.phone.read_gate = threading.Event()
    job = s.start(GX)
    assert s.phone.reading.wait(5)
    assert s.start(GX) is job
    with pytest.raises(FramesJobBusyError):
        s.start(VIDEOS[0])
    with pytest.raises(FramesJobBusyError):
        s.previews.start_frames_job(s.phone.id, VIDEOS[0])
    s.previews.cancel_frames_job()
    if not job.finished:
        with pytest.raises(FramesJobBusyError):  # that one will not finish the transfer
            s.start(GX)


def test_the_lrv_is_not_the_video(s):
    s.phone.read_gate = threading.Event()
    s.previews.start_frames_job(s.phone.id, GX)
    assert s.phone.reading.wait(5)
    with pytest.raises(FramesJobBusyError):
        s.start(GX)
    s.phone.read_gate.set()
    s.previews.wait()
    assert s.play(GX)["state"] == "done" and s.reads() == ["lrv", "gopro"]


def test_a_transfer_for_stills_counts_for_playing(s):
    s.phone.read_gate = threading.Event()
    job = s.previews.start_frames_job(s.phone.id, VIDEOS[0])
    assert s.phone.reading.wait(5) and s.start(VIDEOS[0]) is job


def test_many_requests_at_once_start_one_transfer(s):
    results, barrier = [], threading.Barrier(12)

    def ask():
        barrier.wait(5)
        results.append(s.start(VIDEOS[0]))

    workers = [threading.Thread(target=ask) for _ in range(12)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(10)
    s.previews.wait()
    assert len(results) == 12 and len({id(job) for job in results if job is not None}) == 1
    assert s.reads() == ["v0"] and s.ready() == [0]


def test_a_transfer_that_ends_while_another_request_looks(s, monkeypatch):
    phone, jobs = s.previews._phone, []

    def slow(source_id):
        found = phone(source_id)
        if not jobs:
            jobs.append(None)
            jobs[0] = s.start(VIDEOS[0])
            s.previews.wait()
        return found

    monkeypatch.setattr(s.previews, "_phone", slow)
    assert s.start(VIDEOS[0]) is None and jobs[0].status()["state"] == "done" and s.reads() == ["v0"]


def test_starting_never_waits_for_the_phone(s):
    with wpd.LOCK:  # e.g. previews are being read; the lock is reentrant, so ask from another thread
        jobs = []
        worker = threading.Thread(target=lambda: jobs.append(s.start(VIDEOS[0])))
        worker.start()
        worker.join(5)
        assert not worker.is_alive() and jobs[0].status()["state"] in ("pending", "transferring")
        assert s.previews._lock.acquire(timeout=1)
        s.previews._lock.release()
        assert s.phone.calls == [] and s.phone.listed == []
    s.previews.wait()
    assert jobs[0].status()["state"] == "done"


# ---------------------------------------------------------------- at most two stay
def test_the_two_videos_watched_last_stay(s, started):
    for i in (0, 1):
        s.play(VIDEOS[i])
    assert s.ready() == [0, 1]
    s.file(VIDEOS[0])
    s.play(VIDEOS[2])
    assert s.ready() == [0, 2]
    s.previews.open_video(s.phone.id, VIDEOS[0])
    assert started == [(str(s.file(VIDEOS[0])),)]
    s.play(VIDEOS[3])
    assert s.ready() == [0, 3]
    s.info(VIDEOS[0])  # asking is not watching
    s.job(f"{CAMERA}/blue.mp4")  # for its stills
    assert s.ready() == [3] and s.info(f"{CAMERA}/blue.mp4")["ready"] is True and len(s.files()) == 2


def test_never_more_than_two_even_during_a_transfer(s):
    for i in (0, 1):
        s.play(VIDEOS[i])
    s.phone.read_gate, s.phone.reading = threading.Event(), threading.Event()
    s.start(VIDEOS[2])
    assert s.phone.reading.wait(5)
    assert len(s.files()) == 2 and s.ready() == [1]


def test_the_lrv_takes_no_place(s):
    for i in (0, 1):
        s.play(VIDEOS[i])
    s.job(GX)
    assert s.ready() == [0, 1]


def test_clearing_the_cache_removes_the_videos(s):
    job = s.start(VIDEOS[0])
    s.previews.wait()
    s.previews.clear_cache()
    assert s.ready() == [] and s.files() == [] and job.status()["playable"] is False
    assert s.info(VIDEOS[0])["needs_transfer"] is True
    with pytest.raises(NotTransferredError):
        s.file(VIDEOS[0])
    assert s.play(VIDEOS[0])["state"] == "done" and s.ready() == [0]


def test_a_video_that_vanished_is_transferred_again(s):
    s.play(VIDEOS[0])
    os.remove(s.media.base / "tmp" / s.files()[0])
    assert s.info(VIDEOS[0])["ready"] is False
    assert s.play(VIDEOS[0])["state"] == "done" and s.reads() == ["v0", "v0"]


@windows_only
def test_a_video_open_in_a_player_stays_and_is_removed_later(s):
    s.play(VIDEOS[0])
    s.play(VIDEOS[1])
    player = open(s.file(VIDEOS[0]), "rb")
    s.file(VIDEOS[1])
    try:
        assert player.read(10) == b"A" * 10
        assert s.play(VIDEOS[2])["state"] == "done"
        assert s.ready() == [0, 1, 2] and player.read() == content(0)[10:]
        s.restart()  # the program was started again meanwhile
        assert s.ready() == [0]
        assert s.play(VIDEOS[2])["state"] == "done" and s.ready() == [0, 2]
    finally:
        player.close()
    assert s.play(VIDEOS[3])["state"] == "done" and s.ready() == [2, 3]


@windows_only
def test_a_video_still_open_is_removed_at_the_next_start(s, caplog):
    s.play(VIDEOS[0])
    with open(s.file(VIDEOS[0]), "rb"):
        s.restart()
        assert s.ready() == [0]
        assert [r.exc_info for r in caplog.records] == [None] * len(caplog.records)
    s.restart()
    assert s.ready() == [] and s.files() == []


def test_only_own_files_are_removed(s):
    s.play(VIDEOS[0])
    key, tmp = "0" * 40, s.media.base / "tmp"
    old = put(tmp / f"play-{key}.mov", b"x")  # of an earlier start
    others = ["play-.mp4", "play-notes.mp4", f"play-{key}.txt", f"play-{key}.mp4.bak", f"play-{key}", f"x-play-{key}.mp4",
              f"play-{key}0.mp4", f"play-{'g' * 40}.mp4", "keep.mp4"]
    for name in others:
        put(tmp / name, b"x")
    s.play(VIDEOS[1])
    assert not old.exists() and s.ready() == [0, 1]
    s.restart()
    assert s.files() == sorted(others) and s.ready() == []


# ---------------------------------------------------------------- free space
@pytest.fixture
def space(s, monkeypatch):
    """A drive on which only the temp files take up space, ``space.free`` bytes without any."""
    drive = SimpleNamespace(free=10**12)

    def disk_usage(path):
        used = sum((s.media.base / "tmp" / name).stat().st_size for name in s.files())
        return SimpleNamespace(free=drive.free - used)

    monkeypatch.setattr(media_preview.shutil, "disk_usage", disk_usage)
    return drive


def test_videos_make_room_for_the_next_one(s, space):
    for i in (0, 1):
        s.play(VIDEOS[i])
    space.free = SPACE_RESERVE + 5200 + 5100  # v1 may stay
    assert s.play(VIDEOS[2])["state"] == "done" and s.ready() == [1, 2]
    space.free = SPACE_RESERVE + 5300  # nothing may
    assert s.play(VIDEOS[3])["state"] == "done" and s.ready() == [3]
    space.free -= 1
    s.phone.calls.clear()
    with pytest.raises(InsufficientSpaceError):
        s.start(GX)
    assert s.phone.calls == [] and s.previews.job.finished


def test_videos_make_room_for_other_transfers_only_if_needed(s, space, monkeypatch):
    monkeypatch.setattr(media_preview, "MTP_IN_MEMORY", 10)  # large pictures go through a file
    size = len(s.phone.contents["red"])
    for i in (0, 1):
        s.play(VIDEOS[i])
    s.view(PHOTO)
    assert s.ready() == [0, 1]
    s.previews.cache.discard(s.previews.cache.path(s.previews._item(s.phone.id, PHOTO).key("view")))
    space.free = SPACE_RESERVE + size + 5100
    s.view(PHOTO)
    assert s.ready() == [1]
    space.free = SPACE_RESERVE + 700
    assert s.job(GX)["state"] == "done" and s.ready() == []


# ---------------------------------------------------------------- API
MOVIE = "DCIM/Camera/20240101_080000.mp4"
DATA = bytes(range(256)) * 1200  # more than one chunk of the response
GETS, POSTS = ("play", "video"), ("play", "open")


def ask(client, method, name, source, path, **headers):
    url = f"/api/media/{name}"
    if method == "GET":
        return client.get(url, params={"source": source, "path": path}, headers=headers)
    return client.post(url, json={"source": source, "path": path}, headers={**WRITE_HEADERS, **headers})


def everything(client, source, path) -> dict:
    """Status and code of all four requests for a file."""
    answers = {}
    for method, name in [("GET", n) for n in GETS] + [("POST", n) for n in POSTS]:
        r = ask(client, method, name, source, path)
        code = r.json().get("detail", {}).get("code") if r.headers["content-type"] == "application/json" else None
        answers[f"{method} {name}"] = (r.status_code, code)
    return answers


def all_of(status, code) -> dict:
    return dict.fromkeys(("GET play", "GET video", "POST play", "POST open"), (status, code))


@pytest.fixture
def movies(client, gallery):
    """(client, source id) of the indexed gallery."""
    put(gallery / MOVIE, DATA)
    client.app.state.media.previews.auto = False
    return client, add_and_index(client, gallery)


def test_a_local_video_is_played_from_where_it_is(movies, gallery, started):
    client, source = movies
    before = snapshot(gallery)
    r = ask(client, "GET", "play", source, MOVIE)
    assert r.status_code == 200 and r.json() == {
        "path": MOVIE, "ready": True, "needs_transfer": False, "size": len(DATA), "estimated_seconds": None}
    r = ask(client, "GET", "video", source, MOVIE)
    assert r.status_code == 200 and r.content == DATA and r.headers["content-length"] == str(len(DATA))
    assert (r.headers["content-type"], r.headers["accept-ranges"]) == ("video/mp4", "bytes")
    assert r.headers["cache-control"] == "private, no-cache" and "content-disposition" not in r.headers
    r = ask(client, "POST", "play", source, MOVIE)
    assert (r.status_code, r.json()["detail"]["code"]) == (400, "wrong_kind")
    r = ask(client, "POST", "open", source, MOVIE)
    assert (r.status_code, r.json()) == (200, {"ok": True}) and started == [(str(gallery / MOVIE),)]
    assert snapshot(gallery) == before and client.app.state.media.previews.job is None
    assert transfer_files(client.app.state.media) == []


N = len(DATA)


@pytest.mark.parametrize("asked, start, end", [
    ("0-0", 0, 1), ("0-99", 0, 100), ("100000-230000", 100_000, 230_001), (f"{N - 1}-{N - 1}", N - 1, N),
    ("-500", N - 500, N), (f"-{N + 5}", 0, N), ("1000-", 1000, N), (f"{N - 10}-{N + 10}", N - 10, N), ("0-", 0, N),
])
def test_parts_of_a_video(movies, asked, start, end):
    client, source = movies
    r = ask(client, "GET", "video", source, MOVIE, Range=f"bytes={asked}")
    assert r.status_code == 206 and r.content == DATA[start:end]
    assert r.headers["content-range"] == f"bytes {start}-{end - 1}/{N}"
    assert r.headers["content-length"] == str(end - start) and r.headers["content-type"] == "video/mp4"


@pytest.mark.parametrize("asked", [f"bytes={N}-", f"bytes={N + 5}-{N + 9}", "bytes=-0"])
def test_parts_after_the_end(movies, asked):
    client, source = movies
    r = ask(client, "GET", "video", source, MOVIE, Range=asked)
    assert r.status_code == 416 and r.headers["content-range"] == f"bytes */{N}"


@pytest.mark.parametrize("asked", ["bytes=5-2", "bytes=x-y", "bytes=", "lines=0-5", "nonsense"])
def test_broken_ranges(movies, asked):
    client, source = movies
    assert ask(client, "GET", "video", source, MOVIE, Range=asked).status_code == 400


def test_an_old_part_is_not_mixed_with_a_new_file(movies):
    client, source = movies
    etag = ask(client, "GET", "video", source, MOVIE).headers["etag"]
    assert ask(client, "GET", "video", source, MOVIE, Range="bytes=0-9", **{"If-Range": etag}).status_code == 206
    assert ask(client, "GET", "video", source, MOVIE, Range="bytes=0-9", **{"If-Range": '"old"'}).status_code == 200


def test_types_do_not_come_from_the_registry(client, tmp_path, monkeypatch):
    assert VIDEO_TYPES.keys() == MEDIA_VIDEO_EXTENSIONS
    monkeypatch.setattr("mimetypes.guess_type", lambda *a, **k: pytest.fail("may be anything on this computer"))
    for ext in VIDEO_TYPES:
        put(tmp_path / "clips" / f"a{ext.upper()}", b"v")
    client.app.state.media.previews.auto = False
    source = add_and_index(client, tmp_path / "clips")
    for ext, media_type in VIDEO_TYPES.items():
        r = ask(client, "GET", "video", source, f"a{ext.upper()}")
        assert (r.status_code, r.headers["content-type"]) == (200, media_type) and media_type.startswith("video/")


def test_only_indexed_videos(movies, gallery, started, monkeypatch):
    client, source = movies
    put(gallery / "DCIM" / "Camera" / "new.mp4", b"v")
    put(gallery / "DCIM" / "Camera" / "tool.exe", b"v")
    for path in ("DCIM/Camera/new.mp4", "DCIM/Camera/tool.exe", "DCIM/Camera/missing.mp4", "DCIM/100GOPRO/GL010141.LRV",
                 "DCIM/Camera", MOVIE + ":x.mp4"):
        assert everything(client, source, path) == all_of(404, "not_found"), path
    assert everything(client, "dir-0123456789abcdef", MOVIE) == all_of(404, "not_found")
    for path in ("DCIM/Camera/20250131_142205.jpg", "DCIM/Camera/20250131_142206.heic"):
        assert everything(client, source, path) == all_of(400, "wrong_kind"), path
    monkeypatch.setattr(media_preview, "MEDIA_VIDEO_EXTENSIONS", frozenset({".mov"}))
    assert everything(client, source, MOVIE) == all_of(400, "wrong_kind")
    assert started == []


@pytest.mark.parametrize("path", TRAVERSAL + ["../x.mp4", "..\\x.mp4", "C:\\x.mp4", "\\\\server.invalid\\share\\x.mp4",
                                              "//server.invalid/share/x.mp4"])
def test_no_way_out_of_the_source(movies, gallery, started, path):
    client, source = movies
    put(gallery.parent / "x.mp4", b"v")
    assert everything(client, source, path) == all_of(400, "invalid_path") and started == []


def test_play_and_open_need_the_custom_header(movies, started):
    client, source = movies
    for name in POSTS:
        url, body = f"/api/media/{name}", {"source": source, "path": MOVIE}
        for headers in ({}, {**WRITE_HEADERS, "Origin": "https://evil.example"}):
            r = client.post(url, json=body, headers=headers)
            assert (r.status_code, r.json()["detail"]["code"]) == (403, "forbidden_origin"), name
    assert started == [] and client.get("/api/media/open", params=body).status_code == 405


def test_changed_and_missing_files(movies, gallery, started):
    client, source = movies
    outdated = {name: (409, "index_outdated") for name in ("GET play", "GET video", "POST open")}
    missing = {name: (409, "file_missing") for name in outdated}
    gone = {name: (409, "source_disconnected") for name in outdated}
    put(gallery / MOVIE, DATA + b"x")
    assert everything(client, source, MOVIE) == {**outdated, "POST play": (400, "wrong_kind")}
    os.remove(gallery / MOVIE)
    assert everything(client, source, MOVIE) == {**missing, "POST play": (400, "wrong_kind")}
    os.rename(gallery, gallery.with_name("unplugged"))  # inside tmp_path
    assert everything(client, source, MOVIE) == {**gone, "POST play": (400, "wrong_kind")}  # just now
    client.app.state.media.previews._sources = (-1e9, {})
    assert everything(client, source, MOVIE) == all_of(409, "source_disconnected")
    assert started == []


@pytest.mark.parametrize("error, status, code", [
    (OSError(0, "no program for this type", None, 1155), 500, "open_failed"), (FileNotFoundError(), 404, "not_found"),
    (NotImplementedError(), 501, "unsupported"), (system.PathError("invalid_path", "x"), 400, "invalid_path"),
])
def test_errors_of_opening(movies, monkeypatch, caplog, error, status, code):
    client, source = movies

    def open_video(path):
        raise error

    monkeypatch.setattr(system, "open_video", open_video)
    r = ask(client, "POST", "open", source, MOVIE)
    assert (r.status_code, r.json()["detail"]["code"]) == (status, code)
    assert (MOVIE in caplog.text) is (code == "open_failed")


# ---------------------------------------------------------------- network folders
@windows_only
@pytest.mark.parametrize("path", NETWORK_PATHS)
def test_videos_of_a_network_folder_are_never_looked_at(client, media, indexed, disk, started, path):  # noqa: F811
    move_to_network(media, indexed, path)
    assert everything(client, indexed, "b.mp4") == all_of(409, "source_disconnected")
    # even if it were taken for a connected one
    media.provider._drives = lambda: [LocalSource(indexed, "share", path, "folder", None)]
    media.provider.folders = list
    media.previews._sources = (-1e9, {})
    assert everything(client, indexed, "b.mp4") == {**all_of(400, "not_local"), "POST play": (400, "wrong_kind")}
    assert disk == [] and started == []


# ---------------------------------------------------------------- API with a phone
@pytest.fixture
def phone_api(s, manager, index, settings, scan_roots):
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots, s.media), base_url=BASE_URL)
    return SimpleNamespace(client=client, s=s, ask=lambda method, name, path, **headers: ask(
        client, method, name, s.phone.id, path, **headers))


def test_watching_a_phone_video(phone_api, started):
    s, get, video = phone_api.s, phone_api.ask, content(0)
    info = get("GET", "play", VIDEOS[0]).json()
    assert (info["ready"], info["needs_transfer"], info["size"]) == (False, True, len(video))
    for method, name in (("GET", "video"), ("POST", "open")):
        r = get(method, name, VIDEOS[0])
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "not_transferred")
    s.phone.read_gate = threading.Event()
    r = get("POST", "play", VIDEOS[0])
    assert r.status_code == 202 and r.json()["ready"] is False
    job = r.json()["job"]
    assert (job["path"], job["total"], job["play"], job["playable"]) == (VIDEOS[0], len(video), True, False)
    assert s.phone.reading.wait(5)
    again = get("POST", "play", VIDEOS[0])
    assert again.status_code == 202 and again.json()["job"]["state"] == "transferring"
    r = get("POST", "play", VIDEOS[1])
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "frames_job_running")
    s.phone.read_gate.set()
    s.previews.wait()
    job = phone_api.client.get("/api/media/frames/job").json()["job"]
    assert (job["state"], job["playable"], job["bytes"]) == ("done", True, len(video))

    s.unplug()
    assert get("GET", "play", VIDEOS[0]).json()["ready"] is True
    r = get("POST", "play", VIDEOS[0])
    assert (r.status_code, r.json()) == (202, {"ready": True, "job": None})
    r = get("GET", "video", VIDEOS[0], Range="bytes=100-199")
    assert r.status_code == 206 and r.content == video[100:200] and r.headers["content-type"] == "video/mp4"
    assert get("GET", "video", VIDEOS[0]).content == video and started == []
    assert get("POST", "open", VIDEOS[0]).json() == {"ok": True}
    assert started == [(str(s.file(VIDEOS[0])),)] and Path(started[0][0]).parent == s.media.base / "tmp"
    assert len(phone_api.client.get("/api/media/frames", params={"source": s.phone.id, "path": VIDEOS[0]})
               .json()["frames"]) == FRAME_COUNT
    assert s.reads() == ["v0"]
    for method, name in (("GET", "play"), ("POST", "play")):
        r = get(method, name, VIDEOS[1])
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "source_disconnected")


def test_no_room_for_a_phone_video(phone_api, monkeypatch):
    monkeypatch.setattr(media_preview.shutil, "disk_usage", lambda path: SimpleNamespace(free=1000))
    r = phone_api.ask("POST", "play", GX)
    assert (r.status_code, r.json()["detail"]["code"]) == (507, "insufficient_space")
    assert phone_api.s.previews.job is None and phone_api.s.files() == []


def test_watching_through_the_api_counts_as_watching(phone_api):
    s = phone_api.s
    for name, method in (("video", "GET"), ("open", "POST")):
        s.previews.clear_cache()
        for i in (0, 1):
            s.play(VIDEOS[i])
        assert phone_api.ask(method, name, VIDEOS[0]).status_code == 200
        phone_api.ask("GET", "play", VIDEOS[1])
        s.play(VIDEOS[2])
        assert s.ready() == [0, 2], name
