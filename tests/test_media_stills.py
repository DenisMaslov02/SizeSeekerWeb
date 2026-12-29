"""Stills of the videos of local sources are made in the background after the tiles, behind everything else."""

import ctypes
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi.testclient import TestClient

from sizeseekerweb import media_preview
from sizeseekerweb.app import create_app
from sizeseekerweb.media_index import SourceDisconnectedError, UnknownSourceError
from sizeseekerweb.media_preview import (
    DATA_DRIVE_FULL,
    FRAME_COUNT,
    FRAME_SIZE,
    SPACE_RESERVE,
    UNPLUGGED_AFTER,
    NoPreviewError,
    PreviewManager,
    PreviewsBusyError,
    run_tool,
)

from .conftest import BASE_URL, PORT, WRITE_HEADERS
from .test_media_index import index_folder, phone_registry
from .test_media_preview import FAKE_TOOLS, FakeRunner, gallery, jpeg_bytes, previews_for, put  # noqa: F401
from .test_media_resume import Phone
from .test_ui_texts import MEDIA_JS, error_texts, texts

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows priorities")


def until(condition, timeout=10) -> None:
    deadline = time.time() + timeout
    while not condition():
        assert time.time() < deadline, "did not happen in time"
        time.sleep(0.005)


class Runner(FakeRunner):
    """Tells tiles from stills; the still number ``hold_at`` (over all videos) waits for ``go``."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.hold_at, self.held, self.go = None, threading.Event(), threading.Event()
        self.broken = {}  # name of a video -> what becomes of its stills: an exit code, "timeout" or an exception

    def stills(self) -> list[str]:
        """The names of the files stills were made from, one for each."""
        return [name for kind, name in self.frames() if kind == "still"]

    def frames(self) -> list[tuple[str, str]]:
        return [("still" if str(FRAME_SIZE) in c[c.index("-vf") + 1] else "tile",
                 os.path.basename(c[c.index("-i") + 1])) for c in self.calls if c[0] == "ffmpeg"]

    def __call__(self, args, timeout):
        result = super().__call__(args, timeout)
        if args[0] != "ffmpeg" or self.frames()[-1][0] == "tile":
            return result
        if self.hold_at is not None and len(self.stills()) == self.hold_at:
            self.hold_at = None
            self.held.set()
            assert self.go.wait(10)
        fate = self.broken.get(os.path.basename(args[args.index("-i") + 1]))
        if isinstance(fate, Exception):
            raise fate
        if fate == "timeout":
            return None
        return result if fate is None else subprocess.CompletedProcess(args, fate, b"", b"broken")


class WithoutDiskWaits:
    """``sqlite3`` for media_preview, whose commits do not wait for the disk (synchronous=OFF).

    These tests are about when stills are made. On CI one commit of the cache that waited for the
    disk took longer than the 5 s of hold() (job 157896963498). The app itself still waits for it.
    """

    def __getattr__(self, name):
        return getattr(sqlite3, name)

    @staticmethod
    def connect(*args, **kwargs):
        db = sqlite3.connect(*args, **kwargs)
        db.execute("PRAGMA synchronous=OFF")
        return db


@pytest.fixture(autouse=True)
def without_disk_waits(monkeypatch):
    """Every test here: the preview cache does not wait for the disk (see WithoutDiskWaits)."""
    monkeypatch.setattr(media_preview, "sqlite3", WithoutDiskWaits())


@pytest.fixture
def s(media, tmp_path):
    """Two folders ``a`` and ``b``: a picture and the videos 1.mp4 to 3.mp4 each, both indexed, nothing made yet."""
    s = SimpleNamespace(media=media, runner=Runner(), runs=[], ids={}, folders={})
    s.previews = previews_for(media, FAKE_TOOLS, s.runner)
    s.previews.requests.rest = s.previews.playing.rest = 0
    real = s.previews._start

    def start(source_id):
        run = real(source_id)
        s.runs.append(next(name for name, i in s.ids.items() if i == source_id))
        return run

    s.previews._start = start
    for name in ("a", "b"):
        s.folders[name] = add_folder(tmp_path / name, name)
        s.ids[name] = index_folder(media, s.folders[name])
    s.a, s.b = s.ids["a"], s.ids["b"]
    yield s
    s.runner.go.set()
    s.previews.cancel()
    s.previews.wait()


def add_folder(root, name):
    put(root / "0.jpg", jpeg_bytes())
    for i in range(1, 4):
        put(root / f"{name}{i}.mp4", name.encode() * (100 + i))
    return root


def hold(s, at=2, source="a"):
    """The run of ``source`` is in the middle of its still number ``at``."""
    s.runner.hold_at = at
    run = s.previews.start(s.ids[source])
    if not s.runner.held.wait(5):  # where it stands, to find out why (seen on CI only)
        stacks = "\n".join(f"--- {t.name}\n" + "".join(traceback.format_stack(sys._current_frames()[t.ident]))
                           for t in threading.enumerate() if t.ident in sys._current_frames())
        pytest.fail(f"still {at} not reached in 5 s: {run.status()}, tools called: {s.runner.calls}\n{stacks}")
    return run


def run_to_the_end(s, source="a"):
    s.previews.start(s.ids[source])
    s.previews.wait()
    return s.previews.run.status()


def item(s, name, source="a"):
    return s.previews._item(s.ids[source], name)


def have_stills(s, source="a") -> list[str]:
    names = [f"{source}{i}.mp4" for i in range(1, 4)]
    return [name for name in names if s.previews._frames_cached(item(s, name, source))]


def parts(s) -> list[str]:
    return [name for name in os.listdir(s.previews.cache.folder) if name.endswith(".part")]


def api_client(s, manager, index, settings, scan_roots):
    return TestClient(create_app(PORT, manager, index, settings, scan_roots, s.media), base_url=BASE_URL)


# ---------------------------------------------------------------- the two stages
def test_stills_are_made_after_all_tiles(s):
    status = run_to_the_end(s)
    assert (status["state"], status["stage"], status["done"], status["total"]) == ("done", "stills", 4, 4)
    assert (status["stills_done"], status["stills_total"]) == (3, 3)
    assert (status["stills_errors"], status["stills_none"], status["waiting"]) == (0, 0, None)
    assert s.runner.frames() == [("tile", f"a{i}.mp4") for i in (1, 2, 3)] + [
        ("still", f"a{i}.mp4") for i in (1, 2, 3) for _ in range(FRAME_COUNT)]
    assert have_stills(s) == ["a1.mp4", "a2.mp4", "a3.mp4"] and s.previews.missing(s.a) == 0


def test_stills_come_from_the_lrv_if_there_is_one(media, gallery):  # noqa: F811
    runner = Runner()
    previews = previews_for(media, FAKE_TOOLS, runner)
    previews.start(index_folder(media, gallery))
    previews.wait()
    assert runner.stills() == (["GL010141.LRV"] * 6 + ["GL010142.LRV"] * 6 + ["20240101_080000.mp4"] * 6)


def test_an_opened_video_shows_its_stills_at_once(s, monkeypatch):
    run_to_the_end(s)
    s.runner.calls.clear()
    monkeypatch.setattr(s.media.provider, "sources", lambda: pytest.fail("looked for the source"))
    real = os.stat

    def stat(path, *args, **kwargs):
        assert not str(path).startswith(str(s.folders["a"])), "looked at the drive"
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    info = s.previews.frames(s.a, "a2.mp4")
    assert info["available"] is True and info["duration"] == 12.0 and s.runner.calls == []
    assert all(s.previews.frame(s.a, "a2.mp4", i)[1] for i in range(FRAME_COUNT))


def test_stills_that_are_there_are_not_made_again(s):
    s.previews.frames(s.a, "a2.mp4")
    s.previews.cache.discard(s.previews.cache.path(item(s, "a2.mp4").key("frame-4")))
    s.runner.calls.clear()
    status = run_to_the_end(s)
    assert status["stills_done"] == 3 and s.runner.stills() == ["a1.mp4"] * 6 + ["a2.mp4"] + ["a3.mp4"] * 6


def test_without_ffmpeg_and_on_phones_there_are_only_tiles(s, tmp_path):
    previews = previews_for(s.media)
    previews.start(s.a)
    previews.wait()
    phone = Phone()
    s.media.provider._phones = lambda: [phone]
    s.media.start(phone.id)
    s.media.wait()
    other = previews_for(s.media, FAKE_TOOLS, s.runner)
    other.start(phone.id)
    other.wait()
    for run in (previews.run.status(), other.run.status()):
        assert (run["state"], run["stage"], run["stills_total"], run["stills_done"]) == ("done", "tiles", 0, 0)
    assert previews.missing(s.a) == 0 and s.runner.stills() == []


def test_a_folder_without_videos_has_no_second_stage(s, tmp_path):
    put(tmp_path / "c" / "1.jpg", jpeg_bytes())
    s.ids["c"] = index_folder(s.media, tmp_path / "c")
    status = run_to_the_end(s, "c")
    assert (status["state"], status["stage"], status["stills_total"]) == ("done", "tiles", 0)


# ---------------------------------------------------------------- what is shown right now goes first
def waits(s, reason) -> None:
    """The run waits for ``reason`` and makes nothing meanwhile."""
    until(lambda: s.previews.run.status()["waiting"] == reason)
    made = len(s.runner.calls)
    time.sleep(0.4)
    assert len(s.runner.calls) == made and s.previews.run.status()["waiting"] == reason


def test_stills_wait_for_requests_before_every_single_one(s):
    run = hold(s, at=2)
    with s.previews.requests:
        s.runner.go.set()
        waits(s, "request")
        assert len(s.runner.stills()) == 2
        with s.previews.requests:
            pass
        waits(s, "request")  # one of two is over
    s.previews.wait()
    assert run.status()["state"] == "done" and len(s.runner.stills()) == 18


def test_tiles_do_not_wait(s):
    with s.previews.requests, s.previews.playing:
        s.previews.start(s.a)
        waits(s, "playing")
        assert s.runner.frames() == [("tile", f"a{i}.mp4") for i in (1, 2, 3)]
        assert s.previews.run.status()["done"] == 4


@pytest.mark.parametrize("ask", [
    lambda s: s.previews.thumb(s.a, "0.jpg"),
    lambda s: s.previews.view(s.a, "0.jpg"),
    lambda s: s.previews.frames(s.a, "a1.mp4"),
    lambda s: s.previews.frame(s.a, "a1.mp4", 0),
    lambda s: s.previews.folder_cover(s.a, ""),
    lambda s: s.previews.target_thumb(str(s.folders["a"] / "0.jpg"), "image", os.stat(s.folders["a"] / "0.jpg")),
], ids=["thumb", "view", "frames", "frame", "cover", "target_thumb"])
def test_everything_that_is_looked_at_counts_as_a_request(s, monkeypatch, ask):
    run_to_the_end(s)
    seen = []
    real = s.previews.cache.get, s.previews.cache.has
    monkeypatch.setattr(s.previews.cache, "get", lambda key: seen.append(s.previews.requests.busy) or real[0](key))
    monkeypatch.setattr(s.previews.cache, "has", lambda key: seen.append(s.previews.requests.busy) or real[1](key))
    assert s.previews.requests.busy is False
    ask(s)
    assert seen and all(seen) and s.previews.requests.busy is False


def test_the_last_request_is_followed_by_a_rest():
    now = [100.0]
    activity = media_preview.Activity(1.0, lambda: now[0])
    assert activity.busy is False
    with pytest.raises(ValueError), activity:
        assert activity.busy is True
        raise ValueError  # a request that fails is over as well
    assert activity.busy is True
    now[0] += 0.9
    assert activity.busy is True
    now[0] += 0.2
    assert activity.busy is False
    assert media_preview.REQUEST_REST == 1.0 and 2 <= media_preview.PLAYING_REST <= 10


def test_a_video_opened_while_its_stills_are_being_made(s):
    run = hold(s, at=2)
    info = s.previews.frames(s.a, "a1.mp4")  # does not wait for the background
    assert info["available"] is True and len(s.runner.stills()) == 2 + 5
    s.runner.go.set()
    s.previews.wait()
    assert run.status()["state"] == "done" and run.status()["stills_errors"] == 0
    assert s.runner.stills().count("a1.mp4") == 7  # only the one that was under way was made twice
    assert have_stills(s) == ["a1.mp4", "a2.mp4", "a3.mp4"] and parts(s) == []


# ---------------------------------------------------------------- playing
def test_waiting_does_not_use_up_the_time_for_the_stills(s, monkeypatch):
    monkeypatch.setattr(media_preview, "FRAMES_TIMEOUT", 0.6)
    run = hold(s, at=2)
    with s.previews.playing:
        s.runner.go.set()
        waits(s, "playing")
        time.sleep(0.8)
    s.previews.wait()
    assert (run.status()["state"], run.status()["stills_errors"]) == ("done", 0) and len(have_stills(s)) == 3


class Server:
    """The app behind a real uvicorn, with a sparse video of 300 MB."""

    size = 300 * 1024 * 1024

    def __init__(self, s, tmp_path, app):
        with open(tmp_path / "a" / "long.mp4", "wb") as f:
            f.truncate(self.size)
        s.media.start(s.a)
        s.media.wait()
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False, lifespan="off"))
        self.thread = threading.Thread(target=self.server.run, args=([self.socket],), daemon=True)
        self.thread.start()
        until(lambda: self.server.started)
        self.path = f"/api/media/video?source={s.a}&path=long.mp4"

    def ask(self, path=None, **headers) -> socket.socket:
        connection = socket.create_connection(self.socket.getsockname(), timeout=10)
        lines = [f"GET {path or self.path} HTTP/1.1", f"Host: 127.0.0.1:{PORT}"]
        lines += [f"{name.replace('_', '-')}: {value}" for name, value in headers.items()]
        connection.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        return connection


@pytest.fixture
def server(s, tmp_path, manager, index, settings, scan_roots):
    server = Server(s, tmp_path, create_app(PORT, manager, index, settings, scan_roots, s.media))
    yield server
    server.server.should_exit = True
    server.thread.join(10)
    server.socket.close()


def test_a_video_counts_as_played_until_the_connection_is_gone(s, server):
    playing = s.previews.playing
    assert playing.count == 0
    first, second = server.ask(), server.ask(Range="bytes=1000000-")
    for connection, code in ((first, b"200"), (second, b"206")):
        assert connection.recv(1000).startswith(b"HTTP/1.1 " + code)
    until(lambda: playing.count == 2)
    time.sleep(0.5)
    assert playing.count == 2  # the browser has enough for now and does not read on
    second.close()
    until(lambda: playing.count == 1)
    linger = b"\x01" + bytes(3 if os.name == "nt" else 7)  # on, for 0 seconds
    first.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
    first.close()  # with a reset
    until(lambda: playing.count == 0)
    for _ in range(20):  # gone before anything could be sent
        server.ask().close()
    until(lambda: playing.count == 0)
    time.sleep(0.3)
    assert playing.count == 0


def test_answers_without_the_video_are_over_at_once(s, server, tmp_path):
    etag = re.search(rb'etag: ("\w+")', server.ask(Range="bytes=0-9").recv(1000)).group(1).decode()
    for code, headers in ((b"206", {"Range": "bytes=0-99"}), (b"416", {"Range": f"bytes={Server.size}-"}),
                          (b"400", {"Range": "bytes=9-1"}), (b"200", {"If_None_Match": etag})):
        with server.ask(**headers) as connection:
            assert connection.recv(1000).startswith(b"HTTP/1.1 " + code)
        until(lambda: s.previews.playing.count == 0)
    with server.ask(server.path.replace("long", "none")) as connection:
        assert connection.recv(1000).startswith(b"HTTP/1.1 404")
    assert s.previews.playing.count == 0


def test_a_video_that_vanishes_before_it_is_sent(s, manager, index, settings, scan_roots, monkeypatch):
    client = api_client(s, manager, index, settings, scan_roots)
    monkeypatch.setattr(s.previews, "video_file", lambda source, path: str(s.folders["a"] / "gone.mp4"))
    with pytest.raises(RuntimeError):
        client.get("/api/media/video", params={"source": s.a, "path": "a1.mp4"})
    assert s.previews.playing.count == 0


def test_stills_wait_while_a_video_is_played(s, server):
    run = hold(s, at=2)
    with server.ask() as connection:
        connection.recv(1000)
        until(lambda: s.previews.playing.count == 1)
        s.runner.go.set()
        waits(s, "playing")
    s.previews.wait()
    assert run.status()["state"] == "done" and run.status()["waiting"] is None


# ---------------------------------------------------------------- copying, moving, deleting
def transfer(run=True, deletion=None) -> SimpleNamespace:
    """``media.transfers`` with a run and a deletion that are (not) going on."""
    return SimpleNamespace(run=SimpleNamespace(
        finished=not run, deletion=None if deletion is None else SimpleNamespace(finished=not deletion)))


@pytest.mark.parametrize("busy", [transfer(), transfer(run=False, deletion=True)], ids=["copying", "deleting"])
def test_stills_wait_for_transfers(s, busy):
    run = hold(s, at=2)
    s.media.transfers = busy
    s.runner.go.set()
    waits(s, "transfer")
    s.media.transfers = transfer(run=False, deletion=False)
    s.previews.wait()
    assert run.status()["state"] == "done" and len(have_stills(s)) == 3


def test_nothing_is_known_about_transfers(s):
    for nothing in (SimpleNamespace(run=None), transfer(run=False), None):
        s.media.transfers = nothing
        assert s.previews._transferring() is False
    if hasattr(s.media, "transfers"):
        del s.media.transfers
    assert s.previews._transferring() is False


def test_a_transfer_ends_the_tool_that_has_the_original_open(media, tmp_path, monkeypatch):
    """Windows could not move a file to the recycle bin that ffmpeg is just reading."""
    runner = Runner()
    tool = SimpleNamespace(started=threading.Event(), ended=0, background=set())

    def run(args, timeout, stop=None):
        still = args[0] == "ffmpeg" and str(FRAME_SIZE) in args[args.index("-vf") + 1]
        tool.background.add((still, stop is not None))
        if len(runner.stills()) == 1 and not tool.ended:
            tool.started.set()
            until(stop)
            tool.ended += 1
            raise media_preview.ToolStopped
        return runner(args, timeout)

    monkeypatch.setattr(media_preview, "run_tool", run)
    previews = PreviewManager(media, tools=FAKE_TOOLS, auto=False)
    source_id = index_folder(media, add_folder(tmp_path / "a", "a"))
    previews.start(source_id)
    assert tool.started.wait(5)
    media.transfers = transfer()
    until(lambda: tool.ended == 1 and previews.run.status()["waiting"] == "transfer")
    media.transfers = transfer(run=False)
    previews.wait()
    status = previews.run.status()
    assert (status["state"], status["stills_done"], status["stills_errors"]) == ("done", 3, 0)
    assert len(runner.stills()) == 18 and previews.cache.failures() == set()
    assert (True, True) in tool.background and (True, False) not in tool.background  # every still of the run
    for i in range(FRAME_COUNT):
        previews.cache.discard(previews.cache.path(previews._item(source_id, "a1.mp4").key(f"frame-{i}")))
    tool.background.clear()
    previews.frames(source_id, "a1.mp4")
    assert all(not stop for _still, stop in tool.background)  # the user is waiting for these


# ---------------------------------------------------------------- the tool itself
PYTHON = sys._base_executable  # not the launcher of a venv, which starts a second process


@windows_only
def test_tools_in_the_background_have_a_low_priority():
    code = "import ctypes; k = ctypes.windll.kernel32; print(k.GetPriorityClass(ctypes.c_void_p(-1)))"
    usual = run_tool([PYTHON, "-c", code], 30).stdout
    low = run_tool([PYTHON, "-c", code], 30, stop=lambda: False).stdout
    own = ctypes.windll.kernel32.GetPriorityClass(ctypes.c_void_p(-1))  # a low one is handed down
    assert int(low) == media_preview.BELOW_NORMAL_PRIORITY_CLASS == 0x4000
    assert int(usual) == (0x20 if own not in (0x40, 0x4000) else own)


def test_tools_in_the_background_can_be_ended(monkeypatch):
    started = []

    class Recorded(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            started.append(self)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(media_preview.subprocess, "Popen", Recorded)
    sleeping = [PYTHON, "-c", "import time; time.sleep(60)"]
    stop = threading.Event()
    threading.Timer(0.5, stop.set).start()
    begin = time.monotonic()
    with pytest.raises(media_preview.ToolStopped):
        run_tool(sleeping, 30, stop=stop.is_set)
    assert 0.4 < time.monotonic() - begin < 5 and started[0].returncode is not None
    assert run_tool(sleeping, 0.3, stop=lambda: False) is None and started[1].returncode is not None
    result = run_tool([PYTHON, "-c", "print('x' * 200000)"], 30, stop=lambda: False)
    assert result.returncode == 0 and len(result.stdout.strip()) == 200000


# ---------------------------------------------------------------- tiles of other sources go first
def test_a_source_indexed_meanwhile_gets_its_tiles_first(s):
    hold(s, at=2)
    s.previews.auto = True
    s.media.start(s.b)
    s.media.wait()
    until(lambda: s.previews.pending == [s.b])
    s.runner.go.set()
    s.previews.wait()
    frames = s.runner.frames()
    tile = frames.index(("tile", "b1.mp4"))
    assert frames[:tile] == [("tile", f"a{i}.mp4") for i in (1, 2, 3)] + [("still", "a1.mp4")] * 2
    assert s.runs == ["a", "b", "a"]  # the stills of both are finished, without going back and forth
    assert len(have_stills(s, "a")) == len(have_stills(s, "b")) == 3 and len(s.runner.stills()) == 36
    assert s.previews.pending == [] and s.previews.missing(s.a) == s.previews.missing(s.b) == 0


def test_the_source_itself_indexed_again(s):
    hold(s, at=2)
    put(s.folders["a"] / "a4.mp4", b"new")
    s.previews.auto = True
    s.media.start(s.a)
    s.media.wait()
    until(lambda: s.previews.pending == [s.a])
    s.runner.go.set()
    s.previews.wait()
    assert s.runs == ["a", "a"] and s.previews.missing(s.a) == 0
    assert s.runner.frames()[5] == ("tile", "a4.mp4") and s.runner.stills().count("a4.mp4") == 6


def test_starting_another_source_queues_it(s):
    hold(s, at=2)
    assert s.previews.missing(s.a) is None
    assert s.previews.missing(s.b) == 4 + 3  # can be started, unlike during tiles
    assert s.previews.start(s.b) is None and s.previews.start(s.b) is None
    assert s.previews.pending == [s.b] and s.previews.missing(s.b) is None
    with pytest.raises(PreviewsBusyError):
        s.previews.start(s.a)
    with pytest.raises(UnknownSourceError):
        s.previews.start("dir-0000000000000000")
    assert s.previews.pending == [s.b]
    s.runner.go.set()
    s.previews.wait()
    assert s.runs == ["a", "b", "a"] and len(have_stills(s, "b")) == 3


def test_a_source_that_is_not_there_is_not_queued(s):
    hold(s, at=2)
    os.rename(s.folders["b"], s.folders["b"].with_name("unplugged"))  # inside tmp_path
    with pytest.raises(SourceDisconnectedError):
        s.previews.start(s.b)
    assert s.previews.pending == []


def test_during_tiles_another_start_is_still_refused(s, monkeypatch):
    gate = s.runner.gate = threading.Event()
    s.previews.start(s.a)
    assert s.runner.started.wait(5)
    with pytest.raises(PreviewsBusyError):
        s.previews.start(s.b)
    assert s.previews.missing(s.b) is None
    gate.set()


def test_a_source_plugged_in_meanwhile_is_found(s):
    away = s.folders["b"].with_name("away")
    os.rename(s.folders["b"], away)  # inside tmp_path
    hold(s, at=2)
    for _ in range(UNPLUGGED_AFTER):
        assert s.previews.resume() == []
    os.rename(away, s.folders["b"])
    assert s.previews.resume() == [s.b]
    assert s.previews.resume() == [] and s.previews.pending == [s.b]
    s.runner.go.set()
    s.previews.wait()
    assert s.runs == ["a", "b", "a"] and len(have_stills(s, "a")) == len(have_stills(s, "b")) == 3


def test_all_tiles_come_before_all_stills(s):
    assert sorted(s.previews.resume()) == sorted([s.a, s.b])
    s.previews.wait()
    kinds = [kind for kind, _name in s.runner.frames()]
    assert kinds == ["tile"] * 6 + ["still"] * 36 and len(s.runs) == 3


def test_sources_that_only_lack_stills_do_not_interrupt_each_other(s):
    for source in ("a", "b"):
        for name in ("0.jpg", f"{source}1.mp4", f"{source}2.mp4", f"{source}3.mp4"):
            s.previews.thumb(s.ids[source], name)
    first, second = s.previews.resume()
    s.previews.wait()
    assert len(s.runs) == 2 and len(s.runner.stills()) == 36
    assert s.previews.resume() == []


def test_the_order_survives_more_sources(s, tmp_path):
    """c comes while b waits with its stills only, and goes before it."""
    s.ids["c"] = index_folder(s.media, add_folder(tmp_path / "c", "c"))
    hold(s, at=2)
    s.previews.start(s.b)
    s.runner.held.clear()
    s.runner.hold_at = 4  # now in the stills of b
    s.runner.go.set()
    assert s.runner.held.wait(5) and s.previews.pending == [s.a]
    assert s.previews.missing(s.a) is None and s.previews.missing(s.ids["c"]) == 7
    s.previews.start(s.ids["c"])
    s.runner.go.set()
    s.previews.wait()
    assert s.runs[:3] == ["a", "b", "c"] and sorted(s.runs[3:]) == ["a", "b"]
    assert len(s.runner.stills()) == 3 * 18


def test_a_waiting_run_makes_way_too(s):
    s.media.transfers = transfer()
    s.previews.start(s.a)
    waits(s, "transfer")
    s.previews.start(s.b)
    until(lambda: s.runs == ["a", "b"])  # tiles do not wait for the transfer
    waits(s, "transfer")
    assert s.previews.run.source.id == s.b and s.previews.pending == [s.a] and s.runner.stills() == []
    s.media.transfers = None
    s.previews.wait()
    assert s.runs == ["a", "b", "a"] and len(s.runner.stills()) == 36


def test_indexing_leaves_a_queued_source_for_later(s):
    hold(s, at=2)
    s.previews.start(s.b)
    s.media.build = SimpleNamespace(finished=False, description={"id": s.b})
    s.runner.go.set()
    s.previews.wait()
    s.media.build = None
    assert s.runs == ["a", "a"] and len(have_stills(s, "a")) == 3
    assert s.previews.resume() == [s.b]
    s.previews.wait()


# ---------------------------------------------------------------- cancelling and going on
@pytest.mark.parametrize("reason", ["transfer", "playing", "request", None])
def test_cancelling_ends_the_stills_at_once(s, reason):
    run = hold(s, at=8)  # the second still of the second video
    if reason == "transfer":
        s.media.transfers = transfer()
    elif reason:
        {"playing": s.previews.playing, "request": s.previews.requests}[reason].__enter__()
    if reason:
        s.runner.go.set()
        waits(s, reason)
    begin = time.monotonic()
    assert s.previews.cancel() is True
    s.runner.go.set()
    s.previews.wait()
    assert time.monotonic() - begin < 1
    status = run.status()
    assert (status["state"], status["stills_done"], status["waiting"]) == ("cancelled", 1, None)
    assert len(s.runner.stills()) == 8 and parts(s) == []
    assert s.previews.missing(s.a) == 2 and s.previews.open_previews(s.a) == (0, 2)
    assert s.previews.resume() == [s.b]  # a was declined
    s.previews.cancel()


def test_cancelling_ends_the_whole_queue(s):
    hold(s, at=2)
    s.previews.start(s.b)
    assert s.previews.cancel() is True
    s.runner.go.set()
    s.previews.wait()
    assert s.runs == ["a"] and s.previews.pending == [] and s.previews.run.state == "cancelled"
    assert s.previews.resume() == []


def test_cancelling_just_when_the_run_makes_way(s, monkeypatch):
    run = hold(s, at=2)
    real = s.previews._ended

    def ended(*args):
        s.previews.cancel()
        real(*args)

    monkeypatch.setattr(s.previews, "_ended", ended)
    s.previews.start(s.b)
    s.runner.go.set()
    s.previews.wait()
    assert s.runs == ["a"] and s.previews.pending == [] and run.state == "cancelled"


def test_a_cancelled_run_can_be_continued(s, manager, index, settings, scan_roots):
    client = api_client(s, manager, index, settings, scan_roots)

    def missing():
        return client.get("/api/media/previews", params={"source": s.a}).json()["missing"]

    assert missing() == {"source": s.a, "count": 7, "tiles": 4, "stills": 3}
    hold(s, at=8)
    assert missing() is None
    s.previews.cancel()
    s.runner.go.set()
    s.previews.wait()
    assert missing() == {"source": s.a, "count": 2, "tiles": 0, "stills": 2}
    s.runner.calls.clear()
    r = client.post("/api/media/previews", json={"source": s.a}, headers=WRITE_HEADERS)
    assert r.status_code == 202 and {"stage", "stills_done", "stills_total", "waiting"} <= r.json()["run"].keys()
    s.previews.wait()
    assert s.runner.stills() == ["a2.mp4"] * 4 + ["a3.mp4"] * 6
    assert missing() == {"source": s.a, "count": 0, "tiles": 0, "stills": 0}


def test_the_api_queues_another_source(s, manager, index, settings, scan_roots):
    client = api_client(s, manager, index, settings, scan_roots)
    hold(s, at=2)
    r = client.post("/api/media/previews", json={"source": s.b}, headers=WRITE_HEADERS)
    assert r.status_code == 202 and r.json()["pending"] == [s.b]
    r = client.post("/api/media/previews", json={"source": s.a}, headers=WRITE_HEADERS)
    assert r.status_code == 409


def test_the_next_start_of_the_app_goes_on_with_the_stills(s):
    os.rename(s.folders["b"], s.folders["b"].with_name("away"))  # inside tmp_path
    for name in ("0.jpg", "a1.mp4", "a2.mp4", "a3.mp4"):  # as an earlier version left it: all tiles, no stills
        s.previews.thumb(s.a, name)
    again = previews_for(s.media, FAKE_TOOLS, s.runner)
    assert again.missing(s.a) == 3 and again.resume() == [s.a]
    again.wait()
    assert len(have_stills(s)) == 3 and again.missing(s.a) == 0
    assert previews_for(s.media, FAKE_TOOLS, s.runner).resume() == []
    assert previews_for(s.media).resume() == []  # without ffmpeg


def test_asking_for_missing_stills_stays_cheap(s, monkeypatch):
    read, listed = [], []
    files, keys = s.media.media_files, s.previews.cache.keys
    monkeypatch.setattr(s.media, "media_files", lambda source_id: read.append(source_id) or files(source_id))
    monkeypatch.setattr(s.previews.cache, "keys", lambda: listed.append(1) or keys())
    for _ in range(5):
        assert s.previews.open_previews(s.a) == (4, 3)
    assert len(read) == 1 and len(listed) == 1
    s.previews.frames(s.a, "a1.mp4")
    monkeypatch.setattr(s.previews.cache, "has", lambda key: pytest.fail("asked for a single file"))
    for _ in range(5):
        assert s.previews.open_previews(s.a) == (4, 2)
    assert len(read) == 1 and len(listed) == 2


# ---------------------------------------------------------------- failures
def test_a_video_without_possible_stills_is_remembered(s):
    s.runner.broken["a2.mp4"] = 1
    status = run_to_the_end(s)
    assert (status["state"], status["stills_done"], status["stills_errors"], status["stills_none"]) == ("done", 3, 0, 1)
    assert s.previews.cache.failure(item(s, "a2.mp4").key("frames")) == "ffmpeg exit 1"
    assert s.previews.cache.failure(item(s, "a2.mp4").key("thumb")) is None
    assert s.previews.missing(s.a) == 0
    s.runner.calls.clear()
    assert run_to_the_end(s)["stills_none"] == 1 and s.runner.calls == []
    again = previews_for(s.media, FAKE_TOOLS, s.runner)
    assert again.resume() == [s.b]
    again.wait()


def test_no_duration_is_remembered_too(s, monkeypatch):
    s.runner.duration = "N/A"
    assert run_to_the_end(s)["stills_none"] == 3 and s.previews.missing(s.a) == 0
    assert s.previews.cache.failure(item(s, "a1.mp4").key("frames")) == "no duration"


def test_requests_try_again_and_remember_nothing(s):
    s.runner.broken["a1.mp4"] = 1
    with pytest.raises(NoPreviewError):
        s.previews.frames(s.a, "a1.mp4")
    assert s.previews.cache.failures() == set() and s.previews.open_previews(s.a) == (4, 3)
    run_to_the_end(s)
    s.runner.broken.clear()
    assert s.previews.frames(s.a, "a1.mp4")["available"] is True and s.previews.missing(s.a) == 0


def locked(s, monkeypatch):
    def replace(*_args):
        raise PermissionError(13, "in use")

    s.previews.cache.sleep = lambda seconds: None
    real = s.runner.__class__.__call__

    def call(runner, args, timeout):
        if args[0] == "ffmpeg" and str(FRAME_SIZE) in args[args.index("-vf") + 1]:
            monkeypatch.setattr(media_preview.os, "replace", replace)
        return real(runner, args, timeout)

    monkeypatch.setattr(Runner, "__call__", call)


def slow_probe(s, monkeypatch):
    def run(args, timeout):
        return None if args[0] == "ffprobe" and s.previews.run.stage == "stills" else s.runner(args, timeout)

    monkeypatch.setattr(s.previews, "_run_tool", run)


def changed(s, monkeypatch):
    real = s.previews._ensure_frames

    def ensure(source, video, run):
        put(s.folders["a"] / video.path, b"changed")
        return real(source, video, run)

    monkeypatch.setattr(s.previews, "_ensure_frames", ensure)


def changed_while_reading(s, monkeypatch):
    def run(args, timeout):
        if args[0] == "ffmpeg" and str(FRAME_SIZE) in args[args.index("-vf") + 1]:
            put(type(s.folders["a"])(args[args.index("-i") + 1]), b"changed")
            return subprocess.CompletedProcess(args, 1, b"", b"broken")
        return s.runner(args, timeout)

    monkeypatch.setattr(s.previews, "_run_tool", run)


@pytest.mark.parametrize("trouble", [
    lambda s, m: s.runner.broken.update({f"a{i}.mp4": "timeout" for i in (1, 2, 3)}),
    lambda s, m: s.runner.broken.update({f"a{i}.mp4": OSError("no") for i in (1, 2, 3)}),
    locked, slow_probe, changed, changed_while_reading,
], ids=["timeout", "unexpected", "locked", "slow_probe", "changed", "changed_while_reading"])
def test_what_says_nothing_about_the_video_is_not_remembered(s, monkeypatch, trouble):
    trouble(s, monkeypatch)
    status = run_to_the_end(s)
    assert (status["state"], status["stills_done"], status["stills_errors"], status["stills_none"]) == ("done", 3, 3, 0)
    assert s.previews.cache.failures() == set()
    monkeypatch.undo()
    assert s.previews.open_previews(s.a) == (0, 3)
    s.previews._declined.add(s.b)
    assert s.previews.resume() == []  # not over and over


def test_unplugged_during_the_stills(s):
    s.previews._declined.add(s.b)
    away = s.folders["a"].with_name("away")
    run = hold(s, at=8)
    s.runner.broken["a2.mp4"] = 1
    os.rename(s.folders["a"], away)  # inside tmp_path
    s.runner.go.set()
    s.previews.wait()
    status = run.status()
    assert (status["state"], status["error"], status["stills_done"]) == ("error", "source_disconnected", 1)
    assert s.previews.cache.failures() == set() and s.previews.resume() == []
    os.rename(away, s.folders["a"])
    s.runner.broken.clear()
    assert s.previews.resume() == [s.a]
    s.previews.wait()
    assert len(have_stills(s)) == 3


def test_plugged_in_again_at_once(s):
    """Before anybody noticed, when the tiles were all there already."""
    s.previews._declined.add(s.b)
    for name in ("0.jpg", "a1.mp4", "a2.mp4", "a3.mp4"):
        s.previews.thumb(s.a, name)
    run = hold(s, at=8)
    away = s.folders["a"].with_name("away")
    s.runner.broken["a2.mp4"] = 1
    os.rename(s.folders["a"], away)  # inside tmp_path
    s.runner.go.set()
    s.previews.wait()
    os.rename(away, s.folders["a"])
    s.runner.broken.clear()
    assert (run.made, run.stills_made, run.error_message) == (0, 1, "source_disconnected")
    assert s.previews.resume() == [s.a]
    s.previews.wait()
    assert len(have_stills(s)) == 3


def test_a_full_data_drive_ends_the_stills(s, monkeypatch):
    run = hold(s, at=2)
    asked = []
    monkeypatch.setattr(media_preview.shutil, "disk_usage",
                        lambda path: asked.append(path) or SimpleNamespace(free=SPACE_RESERVE - 1))
    s.runner.go.set()
    s.previews.wait()
    assert (run.status()["state"], run.status()["error"]) == ("error", DATA_DRIVE_FULL)
    assert len(s.runner.stills()) <= 6 and s.previews.cache.failures() == set() and asked
    assert s.previews.missing(s.a) >= 2 and s.previews.resume() == [s.b]
    s.previews.wait()


def test_the_cache_cannot_be_cleared_meanwhile(s):
    hold(s, at=2)
    with pytest.raises(PreviewsBusyError):
        s.previews.clear_cache()


class SlowDisk(sqlite3.Connection):
    """A disk like that of CI at times: a commit that waits for it (synchronous not OFF) takes 2 s."""

    def commit(self):
        if self.in_transaction and self.execute("PRAGMA synchronous").fetchone()[0]:
            time.sleep(2)
        super().commit()


def test_holding_the_stills_does_not_wait_for_the_disk(s, monkeypatch):
    """On CI the run was still in the tiles after 5 s, in a commit of the cache (job 157896963498)."""
    connect = media_preview.sqlite3.connect
    monkeypatch.setattr(media_preview.sqlite3, "connect", lambda *args, **kwargs: connect(*args, factory=SlowDisk,
                                                                                          **kwargs))
    hold(s, at=2)
    assert len(s.runner.stills()) == 2


def test_a_transfer_from_the_phone_does_not_stop_the_stills(s):
    s.previews.job = SimpleNamespace(finished=False)
    s.previews.start(s.a)
    until(lambda: s.previews.run.finished)
    s.previews.job = None
    assert len(have_stills(s)) == 3


# ---------------------------------------------------------------- the page
def test_both_counts_are_shown():
    for text in texts("mPreviewsBoth"):
        assert set(re.findall(r"\{(\w+)\}", text)) == {"done", "total", "stills", "stillsTotal"}
    assert texts("mPreviewsBoth")[0] == "Kacheln {done}/{total} · Standbilder {stills}/{stillsTotal}"
    for key in ("mPreviewsRunning", "mPreviewsDone", "mPreviewsIncomplete", "mPreviewsCancelled", "mPreviewsFailed"):
        assert all("{counts}" in text and "{name}" in text for text in texts(key))  # other sources may wait


def test_done_is_only_said_if_no_stills_are_missing():
    assert re.search(r'run\.stills_errors > 0 \? "mPreviewsIncomplete" : "mPreviewsDone"', MEDIA_JS)
    assert "fertig" not in texts("mPreviewsIncomplete")[0] and "done" not in texts("mPreviewsIncomplete")[1]
    assert all("{count}" in text for text in texts("mPreviewsIncomplete") + texts("mStillsNone"))


def test_the_page_tells_what_the_stills_wait_for():
    block = re.search(r"const PAUSED_FOR = \{(.*?)\};", MEDIA_JS).group(1)
    keys = dict(re.findall(r'(\w+): "(\w+)"', block))
    assert keys.keys() == {"transfer", "playing"}
    assert all(text.startswith(("Standbilder pausieren, solange", "Stills pause while")) for key in keys.values()
               for text in texts(key))


def test_a_full_data_drive_has_a_text():
    assert all(text.endswith(".") for text in texts(error_texts()[DATA_DRIVE_FULL]))
