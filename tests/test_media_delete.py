"""Deleting the originals after moving. Only in tmp_path and with fake phones. Nothing here gets into the real
recycle bin: Windows is replaced by ``Shell``, and asked for real only where it must refuse."""

import ctypes
import errno
import itertools
import json
import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import sizeseekerweb
from sizeseekerweb import media_plan, media_transfer, wpd
from sizeseekerweb.app import create_app
from sizeseekerweb.media_index import MediaIndexManager
from sizeseekerweb.media_plan import PlanStore
from sizeseekerweb.media_preview import PreviewManager, Tools
from sizeseekerweb.media_sources import FolderListing, MtpSource
from sizeseekerweb.media_transfer import (
    BIN_RESERVE,
    DELETE_ERRORS,
    BinState,
    Recycling,
    TransferError,
    TransferManager,
    parse_confirmation,
)
from sizeseekerweb.system import PathError

from . import test_media_transfer
from .conftest import BASE_URL, PORT, WRITE_HEADERS, make_junction, stop_previews
from .test_media_index import MTIME, index_folder
from .test_media_phone import SHIFTS
from .test_media_preview import put
from .test_media_transfer import BLUE, CAMERA, GREEN, RED, Device, Phone, World, content, refusal, results

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
OK = "L\u00d6SCHEN"
GIB = 1024**3


class DeletingPhone(Phone):
    """``deleted``: the objects that are really gone. ``sessions``: "read" and "write", as they were opened.

    ``on_delete(object)`` is called instead of deleting and returns what delete_object() returns;
    ``remove(object)`` deletes. ``on_find(object)``: before a session that can write describes an object.
    """

    def __init__(self, *args):
        super().__init__(*args)
        self.deleted, self.sessions, self.asked = [], [], []
        self.on_delete, self.on_find, self.refuses_to_open, self.sticky = None, None, None, False

    def remove(self, name):
        [path] = [p for p in self.files if p.endswith("/" + name)]
        del self.files[path]
        self.deleted.append(name)
        self.update()
        return True

    def open(self):
        self.sessions.append("read")
        return super().open()

    @contextmanager
    def open_for_delete(self):
        assert wpd.LOCK._is_owned()
        self.sessions.append("write")
        if self.refuses_to_open is not None:
            raise self.refuses_to_open
        if self.unplugged:
            raise OSError("ERROR_DEVICE_NOT_CONNECTED")
        yield DeletingDevice(self)
        self.sessions.append("write closed")


class DeletingDevice(Device):
    """Like wpd.DeletingDevice, which is tested below."""

    def object(self, object_id):
        if self.phone.sticky:  # a session that survives plugging in, with other ids
            self.plugged = self.phone.plugged
        return super().object(object_id)

    def object_info(self, object_id):
        if self.phone.on_find is not None:
            self.phone.on_find(self.object(object_id))
        return super().object_info(object_id)

    def delete_object(self, object_id, expected):
        assert wpd.LOCK._is_owned()
        name = self.object(object_id)
        info = super().object_info(object_id)
        assert (info.name, info.size, info.modified) == (expected.name, expected.size, expected.modified)
        self.phone.asked.append(name)
        return (self.phone.on_delete or self.phone.remove)(name)


class Shell:
    """Stands in for Windows and the settings of the recycle bin; the bin is a folder in tmp_path."""

    def __init__(self, folder: Path):
        self.folder, self.asked, self.before = folder, [], None
        self.bin = BinState("{v}", 3, None, 0, 10 * GIB, 0)
        self.does = self.recycle
        folder.mkdir()

    def state(self, path):
        return replace(self.bin) if self.bin.used is None else replace(
            self.bin, used=self.bin.used + sum(p.stat().st_size for p in self.folder.iterdir()))

    def __call__(self, path, state):
        self.asked.append(path)
        return self.does(path)

    def recycle(self, path):
        item = self.folder / f"$R{len(self.asked)}{os.path.splitext(path)[1]}"
        os.rename(path, item)
        return Recycling(str(item))


class DeleteWorld(World):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.shell = Shell(tmp_path / "bin")

    def moved(self, *entries):
        self.plan(*entries)
        run = self.run("move")
        assert run.state == "done"
        self.phone.sessions.clear()
        return run

    def delete(self, run, *numbers):
        numbers = numbers or [f.nr for f in run.files if f.deletable]
        deletion = self.transfers.delete(run.id, body(numbers))
        self.transfers.wait(30)
        assert deletion.finished and deletion.status()["files_done"] == len(numbers)
        assert deletion.status()["current"] is None
        return deletion

    def snapshot(self) -> dict:
        files = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.cam.rglob("*") if p.is_file()}
        return {**files, **self.phone.files}


def body(files, confirm=OK) -> bytes:
    return json.dumps({"confirm": confirm, "files": list(files)}).encode()


def originals(run) -> list[tuple]:
    return [(f.original, f.original_reason) for f in run.files]


def events(w, run, *kinds) -> list[dict]:
    return [e for e in w.log(run) if e["event"] in kinds]


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.setattr(media_transfer, "LOCK_PAUSES", (0.01,))
    monkeypatch.setattr(media_transfer, "OPEN_PAUSE", 0.01)
    monkeypatch.setattr(media_transfer, "TURN", 0.0001)
    monkeypatch.setattr(test_media_transfer, "Phone", DeletingPhone)
    world = DeleteWorld(tmp_path)
    monkeypatch.setattr(media_transfer, "_shell_recycle", world.shell)
    monkeypatch.setattr(media_transfer, "_bin_state", world.shell.state)
    yield world
    world.transfers.cancel(now=True)
    world.transfers.wait(30)
    world.previews.cancel()
    world.previews.wait()


@pytest.fixture
def api(w, manager, index, settings, scan_roots):
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots, w.media), base_url=BASE_URL)
    w.transfers = w.media.transfers
    client.w = w
    yield client
    stop_previews(w.media)


@contextmanager
def nothing_deleted(w):
    before = w.snapshot()
    assert before
    asked = len(w.shell.asked), len(w.phone.asked)
    yield
    w.transfers.wait(30)
    assert w.snapshot() == before and w.phone.deleted == []
    assert (len(w.shell.asked), len(w.phone.asked)) == asked


# ---------------------------------------------------------------- what is supposed to happen
def test_originals_on_a_drive_go_to_the_recycle_bin(w):
    cam = w.index_cam(a__jpg=b"a" * 100, b__jpg=b"b" * 200, c__jpg=b"c")
    run = w.moved((cam, "a.jpg"), (cam, "b.jpg"), (cam, "c.jpg"))
    assert originals(run) == [(None, None)] * 3 and run.status()["deletion"] is None
    deletion = w.delete(run, 1, 2)
    assert (deletion.state, deletion.error) == ("done", None)
    assert originals(run) == [("recycled", None)] * 2 + [(None, None)]
    assert w.names(w.cam) == {"c.jpg": b"c"} and w.names() == {"a.jpg": b"a" * 100, "b.jpg": b"b" * 200, "c.jpg": b"c"}
    assert [Path(f.recycled).read_bytes() for f in run.files[:2]] == [b"a" * 100, b"b" * 200]
    status = run.status()["deletion"]
    assert (status["files"], status["files_done"], status["bytes"], status["bytes_done"]) == (2, 2, 300, 300)
    assert status["counts"]["recycled"] == 2 and status["sizes"]["recycled"] == 300 and sum(status["counts"].values()) == 2

    lines = w.log(run)[-6:]
    assert [(e["event"], e.get("nr")) for e in lines] == [
        ("delete_start", None), ("delete_begin", 1), ("delete", 1), ("delete_begin", 2), ("delete", 2), ("delete_end", None)]
    assert lines[0]["files"] == [1, 2] and lines[1]["path"] == "a.jpg" and lines[1]["copy"] == str(w.target / "a.jpg")
    assert (lines[2]["original"], lines[2]["recycled"]) == ("recycled", run.files[0].recycled)
    assert lines[-1]["state"] == "done" and lines[-1]["counts"]["recycled"] == 2

    assert w.delete(run, 3).state == "done"  # what is left can still follow
    assert w.names(w.cam) == {} and run.status()["deletion"]["files"] == 1


def test_originals_on_a_phone_are_deleted_one_by_one_and_checked(w):
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a")
    run = w.moved((phone, RED), (cam, "a.jpg"), (phone, GREEN))
    deletion = w.delete(run)
    assert deletion.state == "done" and originals(run) == [("deleted", None), ("recycled", None), ("deleted", None)]
    assert w.phone.asked == w.phone.deleted == ["red.jpg", "green.jpg"] and BLUE in w.phone.files
    assert w.phone.sessions == ["write", "write closed", "read"]
    assert sorted(w.names()) == ["a.jpg", "green.jpg", "red.jpg"]
    assert [(e["event"], e["nr"], e.get("original")) for e in events(w, run, "delete_begin", "delete", "delete_checked")] == [
        ("delete_begin", 1, None), ("delete", 1, "checking"), ("delete_begin", 3, None), ("delete", 3, "checking"),
        ("delete_checked", 1, "deleted"), ("delete_checked", 3, "deleted"),
        ("delete_begin", 2, None), ("delete", 2, "recycled")]


def test_files_saved_before_can_be_deleted_too(w):
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a")
    w.plan((phone, RED), (cam, "a.jpg"))
    w.run("copy")
    run = w.run("move")
    assert results(run) == [("already_saved", None)] * 2
    w.delete(run)
    assert originals(run) == [("deleted", None), ("recycled", None)] and sorted(w.names()) == ["a.jpg", "red.jpg"]


def test_the_line_in_the_log_comes_first(w, monkeypatch):
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a")
    run = w.moved((phone, RED), (cam, "a.jpg"))
    seen = []

    def look(real):
        def wrapped(*args):
            seen.append((w.log(run)[-1]["event"], w.log(run)[-1]["nr"]))
            return real(*args)
        return wrapped

    w.phone.on_delete, w.shell.does = look(w.phone.remove), look(w.shell.recycle)
    monkeypatch.setattr(media_transfer, "_hold", look(media_transfer._hold))
    w.delete(run)
    assert seen == [("delete_begin", 1)] * 2 + [("delete_begin", 2)] * 2


# ---------------------------------------------------------------- requests that are refused as a whole
BAD_CONFIRMATIONS = ["", "l\u00f6schen", "L\u00f6schen", OK + " ", " " + OK, OK + "\n", "LOESCHEN", "LOSCHEN", "DELETE",
                     unicodedata.normalize("NFD", OK), OK + "\u200b", True, None, 1, [OK], {OK: OK}]


@pytest.mark.parametrize("confirm", BAD_CONFIRMATIONS, ids=ascii)
def test_without_the_confirmation_nothing_is_deleted(api, confirm):
    w = api.w
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a")
    run = w.moved((phone, RED), (cam, "a.jpg"))
    with nothing_deleted(w):
        r = api.post(f"/api/media/runs/{run.id}/delete", content=body([1, 2], confirm), headers=WRITE_HEADERS)
        assert refusal(r) == (400, "not_confirmed")
    assert run.deletion is None and originals(run) == [(None, None)] * 2


BAD_BODIES = [
    b"", b"null", b"[]", b'"x"', b"{", b"\xff\xfe", b"[" * 100_000, b"{}",
    json.dumps({"files": [1]}).encode(), json.dumps({"confirm": OK}).encode(),
    json.dumps({"confirm": OK, "files": [1], "all": True}).encode(),
    json.dumps({"confirm": OK, "files": [1], "Files": [1]}).encode(),
    b'{"confirm": "no", "confirm": "L\\u00d6SCHEN", "files": [1]}',
    b'{"confirm": "L\\u00d6SCHEN", "files": [2], "files": [1]}',
    body([]), body([1, 1]), body([1.0]), body(["1"]), body([True]), body([None]), body([[1]]),
    json.dumps({"confirm": OK, "files": 1}).encode(), json.dumps({"confirm": OK, "files": "1"}).encode(),
    json.dumps({"confirm": OK, "files": {"1": 1}}).encode(), json.dumps({"confirm": OK, "files": None}).encode(),
    body([1]).decode().encode("utf-16"),
]


@pytest.mark.parametrize("data", BAD_BODIES, ids=lambda data: ascii(data[:60]))
def test_only_exactly_the_right_request_counts(api, data):
    w = api.w
    run = w.moved((w.index_cam(a__jpg=b"a"), "a.jpg"))
    with nothing_deleted(w):
        r = api.post(f"/api/media/runs/{run.id}/delete", content=data, headers=WRITE_HEADERS)
        assert refusal(r) == (400, "invalid_request")


def test_the_right_request():
    assert parse_confirmation(body([3, 1])) == [3, 1]
    assert parse_confirmation('{"files":[1],"confirm":"LÖSCHEN"}'.encode()) == [1]


def test_deleting_needs_the_custom_header(api):
    w = api.w
    run = w.moved((w.index_cam(a__jpg=b"a"), "a.jpg"))
    with nothing_deleted(w):
        assert refusal(api.post(f"/api/media/runs/{run.id}/delete", content=body([1]))) == (403, "forbidden_origin")
        r = api.post(f"/api/media/runs/{run.id}/delete", content=body([1]),
                     headers={**WRITE_HEADERS, "Origin": "http://evil.example"})
        assert refusal(r) == (403, "forbidden_origin")


def refuse(w, run_id, numbers, code, status=409, files=None):
    with nothing_deleted(w):
        with pytest.raises(TransferError) as caught:
            w.transfers.delete(run_id, body(numbers))
        assert (caught.value.code, caught.value.status) == (code, status)
        assert caught.value.info.get("files") == files
    assert "write" not in w.phone.sessions


def test_only_the_current_run_counts(w, manager, index, settings, scan_roots):
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a")
    with pytest.raises(TransferError, match="right after"):
        w.transfers.delete("0" * 32, body([1]))
    first = w.moved((phone, RED), (cam, "a.jpg"))
    for run_id in ("0" * 32, first.id.upper(), first.id[:-1], first.id + " ", "", "current", "..\\" + first.id):
        refuse(w, run_id, [1], "unknown_run", 404)
    second = w.run("move")
    assert all(f.deletable for f in first.files)
    refuse(w, first.id, [1], "unknown_run", 404)

    media = MediaIndexManager(w.tmp / "data", w.media.provider)  # the app was started again
    PreviewManager(media, tools=Tools(), auto=False)
    old, w.transfers = w.transfers, TransferManager(media, PlanStore(media))
    w.transfers.clean_up()
    refuse(w, second.id, [1, 2], "unknown_run", 404)
    w.transfers = old
    w.delete(second)
    assert originals(second) == [("deleted", None), ("recycled", None)]


def test_nothing_is_deleted_after_copying(w):
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a")
    w.plan((phone, RED), (cam, "a.jpg"))
    run = w.run("copy")
    for f in run.files:
        f.deletable = True
    refuse(w, run.id, [1, 2], "wrong_mode")


def test_nothing_is_deleted_during_the_run(w):
    gate, reading = threading.Event(), threading.Event()
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a")
    w.phone.on_block = lambda name, count, position: (reading.set(), gate.wait(10))
    w.plan((cam, "a.jpg"), (phone, RED))
    run = w.start("move")
    assert reading.wait(10) and run.files[0].deletable
    with pytest.raises(TransferError) as caught:
        w.transfers.delete(run.id, body([1]))
    assert caught.value.code == "run_running" and w.shell.asked == []
    gate.set()
    w.finish(run)


@pytest.mark.parametrize("state", ["cancelled", "error"])
def test_nothing_is_deleted_if_the_run_did_not_get_to_its_end(w, monkeypatch, state):
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a")
    w.plan((cam, "a.jpg"), (phone, RED))
    real = media_transfer.TransferRun._process

    def process(self, f):
        if f.nr == 2 and state == "error":
            raise RuntimeError("a bug")
        real(self, f)
        if state == "cancelled":
            self.cancel()

    monkeypatch.setattr(media_transfer.TransferRun, "_process", process)
    run = w.run("move")
    assert run.state == state and run.files[0].deletable
    w.phone.sessions.clear()
    refuse(w, run.id, [1], "run_not_done")


def test_one_wrong_number_stops_everything(w):
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a", b__jpg=b"b")
    w.phone.delivers["red.jpg", 2] = b"!" + content("red")[1:]  # H3
    put(w.cam / "same.jpg", b"same")
    cam = index_folder(w.media, w.cam)
    run = w.moved((cam, "a.jpg"), (phone, RED), (cam, "same.jpg", w.cam), (phone, f"{CAMERA}/no.jpg"), (cam, "b.jpg"))
    assert results(run) == [("copied", None), ("copied", "second_read_differs"), ("skipped", "same_file"),
                            ("skipped", "not_indexed"), ("copied", None)]
    for wrong in (2, 3, 4, 6, 0, -1, 10**30):
        refuse(w, run.id, [1, wrong, 5], "not_deletable", files=[wrong])
    assert originals(run) == [(None, None)] * 5
    w.delete(run, 1)
    asked = len(w.shell.asked)
    with pytest.raises(TransferError) as caught:
        w.transfers.delete(run.id, body([5, 1]))
    assert (caught.value.code, caught.value.info) == ("already_tried", {"files": [1]})
    assert len(w.shell.asked) == asked and (w.cam / "b.jpg").exists()


def test_a_second_try_needs_a_new_run(w):
    cam = w.index_cam(a__jpg=b"a")
    run = w.moved((cam, "a.jpg"))
    w.shell.bin.used = 10 * GIB
    w.delete(run)
    assert originals(run) == [("kept", "recycle_bin_full")]
    w.shell.bin.used = 0
    refuse(w, run.id, [1], "already_tried", files=[1])
    run = w.run("move")
    w.delete(run)
    assert originals(run) == [("recycled", None)] and w.names() == {"a.jpg": b"a"}


def test_only_one_at_a_time(w):
    """Of many requests at once only one starts, and no run meanwhile."""
    cam = w.index_cam(a__jpg=b"a", b__jpg=b"b")
    run = w.moved((cam, "a.jpg"), (cam, "b.jpg"))
    gate, barrier, answers = threading.Event(), threading.Barrier(8), []
    w.shell.does = lambda path: (gate.wait(10), w.shell.recycle(path))[1]
    real = media_transfer.RunLog

    def slow(*args, **kwargs):
        time.sleep(0.05)
        return real(*args, **kwargs)

    media_transfer.RunLog = slow
    try:
        def ask():
            barrier.wait()
            try:
                answers.append(w.transfers.delete(run.id, body([1, 2])).state)
            except TransferError as exc:
                answers.append(exc.code)

        threads = [threading.Thread(target=ask) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    finally:
        media_transfer.RunLog = real
    assert sorted(answers) == ["delete_running"] * 7 + ["running"]
    with pytest.raises(TransferError) as caught:
        w.start("copy")
    assert caught.value.code == "delete_running" and w.transfers.check()["error"]["code"] == "delete_running"
    with pytest.raises(TransferError, match="being deleted"):
        w.transfers.delete_preview(run.id)
    gate.set()
    w.transfers.wait()
    assert originals(run) == [("recycled", None)] * 2 and len(w.shell.asked) == 2
    assert w.start("copy").id != run.id


# ---------------------------------------------------------------- right before deleting: the copy
def replaced(path):
    data, st = path.read_bytes(), path.stat()
    os.rename(path, path.with_suffix(".old"))
    path.write_bytes(data)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def rewritten(path):
    st = path.stat()
    path.write_bytes(b"?" * st.st_size)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


def other_size(path):
    """Only the size tells."""
    st = path.stat()
    with open(path, "ab") as file:
        file.write(b"!")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def folder_instead(path):
    path.unlink()
    path.mkdir()


COPY_CHANGES = {
    "missing": (lambda path: path.unlink(), "copy_missing"),
    "folder missing": (lambda path: os.rename(path.parent, path.parent.with_name("away")), "copy_missing"),
    "shorter": (lambda path: os.truncate(path, 1), "copy_changed"),
    "only another size": (other_size, "copy_changed"),
    "replaced by the same content": (replaced, "copy_changed"),
    "rewritten": (rewritten, "copy_changed"),
    "a folder": (folder_instead, "copy_unreadable"),
}


@pytest.mark.parametrize("change", COPY_CHANGES)
def test_the_copy_has_to_be_the_checked_one(w, change):
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a" * 50)
    run = w.moved((phone, RED), (cam, "a.jpg", w.target))
    action, reason = COPY_CHANGES[change]
    with nothing_deleted(w):
        action(w.target / "red.jpg")
        if w.target.exists():
            action(w.target / "a.jpg")
        assert w.delete(run).state == "done"
    if change == "a folder" and sys.platform != "win32":
        reason = "copy_changed"
    assert originals(run) == [("kept", reason)] * 2


def test_a_link_is_no_copy(w):
    cam = w.index_cam(a__jpg=b"a" * 50)
    run = w.moved((cam, "a.jpg"))
    copy = w.target / "a.jpg"
    os.rename(copy, w.target / "moved.jpg")
    try:
        os.symlink(w.target / "moved.jpg", copy)
    except OSError:
        pytest.skip("no symbolic links without the privilege")
    with nothing_deleted(w):
        w.delete(run)
    assert originals(run) == [("kept", "copy_changed")]


@pytest.mark.parametrize("what", ["folder", "junction"])
def test_only_a_plain_file_is_a_copy(tmp_path, what):
    """Even if everything else fits."""
    path = tmp_path / "a.jpg"
    (tmp_path / "folder").mkdir()
    if what == "folder":
        path.mkdir()
    elif not make_junction(path, tmp_path / "folder"):
        pytest.skip("no junctions here")
    f = SimpleNamespace(copy=str(path), copy_state=media_transfer._state(os.lstat(path)))
    with pytest.raises(media_transfer.Problem) as caught:
        media_transfer._check_copy(f)
    assert caught.value.reason == "copy_changed"


# ---------------------------------------------------------------- drives that are not local any more
def not_local(monkeypatch, folder, how):
    """From now on ``folder`` is on a network drive, behind a link to one, or a network path itself."""
    def inside(path):
        return str(path).startswith(str(folder))

    def check(path):
        if inside(path):
            raise PathError("not_local", "a network path")
        check_path(path)

    check_path, drive_type, realpath = media_transfer.check_path, media_plan.drive_type, os.path.realpath
    if how == "drive":
        monkeypatch.setattr(media_plan, "drive_type", lambda path: "network" if inside(path) else drive_type(path))
    elif how == "link":
        monkeypatch.setattr(os.path, "realpath", lambda path, **kwargs: (
            r"\\server.invalid\share" if inside(path) else realpath(path, **kwargs)))
    else:
        monkeypatch.setattr(media_transfer, "check_path", check)


@pytest.mark.parametrize("how", ["drive", "link", "path"])
@pytest.mark.parametrize("place", ["target", "cam"])
def test_a_run_only_uses_local_drives(w, monkeypatch, place, how):
    """Checked for every file: the start of the run may be hours ago."""
    cam = w.index_cam(a__jpg=b"a")
    w.plan((cam, "a.jpg"))
    real = media_transfer.TransferRun._process

    def process(self, f):
        not_local(monkeypatch, getattr(w, place), how)
        real(self, f)

    monkeypatch.setattr(media_transfer.TransferRun, "_process", process)
    run = w.run("move")
    assert results(run) == [("skipped", "not_local")] and not run.files[0].deletable
    assert w.names() == {} and events(w, run, "part") == []


@pytest.mark.parametrize("how", ["drive", "link", "path"])
@pytest.mark.parametrize("place, reason", [("target", "copy_unreadable"), ("cam", "not_local")])
def test_originals_and_copies_have_to_be_on_local_drives(w, monkeypatch, place, reason, how):
    run = w.moved((w.index_cam(a__jpg=b"a"), "a.jpg"))
    assert run.files[0].deletable
    with nothing_deleted(w):
        not_local(monkeypatch, getattr(w, place), how)
        assert w.delete(run).state == "done"
    assert originals(run) == [("kept", reason)]


@windows_only
def test_the_copy_is_kept_open_while_the_original_is_deleted(w):
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a" * 50)
    run = w.moved((phone, RED), (cam, "a.jpg"))
    tried = []

    def attack(copy, real):
        def wrapped(*args):
            for action in (os.remove, lambda p: os.rename(p, str(p) + "x"), lambda p: open(p, "r+b")):
                with pytest.raises(PermissionError):
                    action(copy)
                tried.append(copy.name)
            return real(*args)
        return wrapped

    w.phone.on_delete = attack(w.target / "red.jpg", w.phone.remove)
    w.shell.does = attack(w.target / "a.jpg", w.shell.recycle)
    w.delete(run)
    assert tried == ["red.jpg"] * 3 + ["a.jpg"] * 3 and originals(run) == [("deleted", None), ("recycled", None)]


def test_everything_stops_if_the_copy_is_lost_meanwhile(w, monkeypatch):
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a", b__jpg=b"b")
    run = w.moved((phone, RED), (phone, GREEN), (cam, "a.jpg"))
    real = media_transfer._check_copy
    calls = []

    def check(f):
        calls.append(f.nr)
        if len(calls) == 2:
            raise media_transfer.Problem("copy_missing")
        real(f)

    monkeypatch.setattr(media_transfer, "_check_copy", check)
    deletion = w.delete(run)
    assert (deletion.state, deletion.error) == ("error", "copy_lost") and calls == [1, 1]
    assert originals(run) == [("deleted", "copy_lost"), ("kept", "stopped"), ("kept", "stopped")]
    assert w.phone.deleted == ["red.jpg"] and w.shell.asked == []
    with pytest.raises(TransferError) as caught:
        w.transfers.delete(run.id, body([2]))
    assert caught.value.code == "delete_stopped"


# ---------------------------------------------------------------- right before deleting: the original
def linked(path):
    target = path.parent.parent / "elsewhere.jpg"
    os.rename(path, target)
    os.symlink(target, path)


def other_date(path):
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 100))


def test_the_original_has_to_be_the_one_that_was_read(w):
    changes = {
        "size.jpg": (lambda p: p.write_bytes(b"longer than before"), "file_changed"),
        "only size.jpg": (other_size, "file_changed"),
        "date.jpg": (other_date, "file_changed"),  # 100 ns
        "replaced.jpg": (replaced, "file_changed"),
        "gone.jpg": (lambda p: p.unlink(), "file_missing"),
        "folder.jpg": (folder_instead, "not_a_file"),
        "fine.jpg": (lambda p: None, None),
    }
    cam = w.index_cam(**{name.replace(".", "__"): name.encode() for name in changes})
    run = w.moved(*((cam, name) for name in changes))
    for name, (action, _reason) in changes.items():
        action(w.cam / name)
    before = w.snapshot()
    assert w.delete(run).state == "done"
    del before[w.cam / "fine.jpg"]
    assert w.snapshot() == before and w.shell.asked == [str(w.cam / "fine.jpg")]
    assert [r for _o, r in originals(run)] == [reason for _action, reason in changes.values()]
    assert [o for o, _r in originals(run)] == ["kept"] * 6 + ["recycled"]


def test_an_original_replaced_by_a_link_stays(w):
    cam = w.index_cam(a__jpg=b"a" * 10)
    run = w.moved((cam, "a.jpg"))
    try:
        linked(w.cam / "a.jpg")
    except OSError:
        os.rename(w.tmp / "elsewhere.jpg", w.cam / "a.jpg")
        (w.cam / "a.jpg").unlink()
        if not make_junction(w.cam / "a.jpg", w.target):
            pytest.skip("no links here")
    w.delete(run)
    assert originals(run) == [("kept", "not_a_file")] and w.shell.asked == [] and os.path.lexists(w.cam / "a.jpg")


def test_a_folder_on_the_way_to_the_original_became_a_junction(w):
    """It leads to a file with the same name, size and date, which is not the original."""
    put(w.cam / "sub" / "a.jpg", b"original")
    put(w.tmp / "other" / "a.jpg", b"anything")
    for path in (w.cam / "sub" / "a.jpg", w.tmp / "other" / "a.jpg"):
        os.utime(path, (MTIME, MTIME))
    run = w.moved((index_folder(w.media, w.cam), "sub/a.jpg"))
    os.rename(w.cam / "sub", w.cam / "renamed")
    if not make_junction(w.cam / "sub", w.tmp / "other"):
        pytest.skip("no junctions here")
    try:
        w.delete(run)
        assert originals(run) == [("kept", "file_changed")] and w.shell.asked == []
        assert (w.tmp / "other" / "a.jpg").read_bytes() == b"anything"
    finally:
        os.rmdir(w.cam / "sub") if os.name == "nt" else os.unlink(w.cam / "sub")


@pytest.mark.parametrize("how", ["hard link", "junction", "itself"])
def test_a_copy_that_is_the_original_by_now(w, how):
    cam = w.index_cam(a__jpg=b"only one")
    run = w.moved((cam, "a.jpg"))
    f = run.files[0]
    link = w.tmp / "link"
    if how == "hard link":
        (w.target / "a.jpg").unlink()
        os.link(w.cam / "a.jpg", w.target / "a.jpg")
    elif how == "junction":
        if not make_junction(link, w.cam):
            pytest.skip("no junctions here")
        f.copy = str(link / "a.jpg")
    else:
        f.copy = f.source_path
    f.copy_state = f.source_state  # as if it had been checked like that
    try:
        with nothing_deleted(w):
            w.delete(run)
        assert originals(run) == [("kept", "same_file")]
    finally:
        if how == "junction":
            os.rmdir(link) if os.name == "nt" else os.unlink(link)


def test_an_unplugged_drive_says_nothing_about_its_files(w):
    cam, other = w.index_cam(a__jpg=b"a", b__jpg=b"b"), index_folder(w.media, put(w.tmp / "two" / "c.jpg", b"c").parent)
    run = w.moved((cam, "a.jpg"), (cam, "b.jpg"), (other, "c.jpg"))
    os.rename(w.cam, w.tmp / "unplugged")
    w.delete(run)
    assert originals(run) == [("kept", "source_disconnected")] * 2 + [("recycled", None)]
    assert w.names(w.tmp / "unplugged") == {"a.jpg": b"a", "b.jpg": b"b"}
    assert [f.tried for f in run.files] == [True, False, True]


# ---------------------------------------------------------------- files that are each other's copy
@pytest.mark.parametrize("count", [2, 3, 5])
@pytest.mark.parametrize("order", ["forwards", "backwards"])
def test_one_file_of_a_ring_always_stays(w, count, order):
    """x.jpg in every folder, each one planned for the next folder: all are "already saved"."""
    folders = [w.tmp / f"f{i}" for i in range(count)]
    for folder in folders:
        put(folder / "x.jpg", b"the same picture")
    sources = [index_folder(w.media, folder) for folder in folders]
    entries = [(sources[i], "x.jpg", folders[(i + 1) % count]) for i in range(count)]
    run = w.moved(*(entries if order == "forwards" else reversed(entries)))
    assert results(run) == [("already_saved", None)] * count and all(f.deletable for f in run.files)
    preview = w.transfers.delete_preview(run.id)
    w.delete(run)
    left = [folder for folder in folders if (folder / "x.jpg").exists()]
    assert len(left) >= 1 and all((folder / "x.jpg").read_bytes() == b"the same picture" for folder in left)
    kept = [f for f in run.files if f.original == "kept"]
    assert len(kept) == len(left) and {f.original_reason for f in kept} == {"last_copy"}
    assert [r["nr"] for r in preview["refused"]] == [f.nr for f in kept]  # announced before
    assert {r["reason"] for r in preview["refused"]} == {"last_copy"}
    for f in run.files:
        if f.original == "recycled":
            assert Path(f.recycled).read_bytes() == b"the same picture"


def test_the_copy_of_a_phone_file_can_be_an_original_too(w):
    phone = w.index_phone()
    w.plan((phone, RED))
    w.run("copy")
    target, last = index_folder(w.media, w.target), w.tmp / "last"
    last.mkdir()
    run = w.moved((target, "red.jpg", last), (phone, RED))
    w.delete(run)
    assert originals(run) == [("recycled", None), ("kept", "last_copy")] and RED in w.phone.files
    assert w.names(last) == {"red.jpg": content("red")}


def test_one_original_from_two_sources(w):
    put(w.cam / "a" / "x.jpg", b"one")
    whole, part = index_folder(w.media, w.cam), index_folder(w.media, w.cam / "a")
    run = w.moved((whole, "a/x.jpg"), (part, "x.jpg"))
    assert all(f.deletable for f in run.files)
    assert [r["reason"] for r in w.transfers.delete_preview(run.id)["refused"]] == ["file_missing"]
    w.delete(run)
    assert originals(run) == [("recycled", None), ("kept", "file_missing")] and w.names() == {"x.jpg": b"one"}


# ---------------------------------------------------------------- the recycle bin
NO_BIN = {
    "removable": dict(drive_type=2), "network": dict(drive_type=4), "unknown drive": dict(drive_type=None),
    "policy": dict(policy="NoRecycleFiles (HKLM)"), "switched off": dict(nuke=1), "nuke unknown": dict(nuke=None),
    "capacity unknown": dict(capacity=None), "capacity 0": dict(capacity=0), "contents unknown": dict(used=None),
    "volume unknown": dict(volume=None),
}


@pytest.mark.parametrize("what", NO_BIN)
def test_without_a_recycle_bin_nothing_is_deleted(w, what):
    cam = w.index_cam(a__jpg=b"a", b__jpg=b"b")
    run = w.moved((cam, "a.jpg"), (cam, "b.jpg"))
    w.shell.bin = replace(w.shell.bin, **NO_BIN[what])
    with nothing_deleted(w):
        preview = w.transfers.delete_preview(run.id)
        assert (preview["files"], preview["sources"]) == (0, [])
        assert [(r["nr"], r["reason"]) for r in preview["refused"]] == [(1, "no_recycle_bin"), (2, "no_recycle_bin")]
        assert w.delete(run).state == "done"
    assert originals(run) == [("kept", "no_recycle_bin")] * 2 and run.files[0].original_detail


def test_the_recycle_bin_fills_up_meanwhile(w):
    cam = w.index_cam(a__jpg=b"a" * 100, b__jpg=b"b" * 100, c__jpg=b"c" * 50, d__jpg=b"d" * 51)
    run = w.moved((cam, "a.jpg"), (cam, "b.jpg"), (cam, "c.jpg"), (cam, "d.jpg"))
    w.shell.bin = replace(w.shell.bin, capacity=GIB, used=GIB - BIN_RESERVE - 150)
    preview = w.transfers.delete_preview(run.id)
    assert [(s["files"], s["bytes"], s["numbers"]) for s in preview["sources"]] == [(2, 150, [1, 3])]
    assert [(r["nr"], r["reason"]) for r in preview["refused"]] == [(2, "recycle_bin_full"), (4, "recycle_bin_full")]
    w.delete(run)
    full = ("kept", "recycle_bin_full")
    assert originals(run) == [("recycled", None), full, ("recycled", None), full]
    assert sorted(w.names(w.cam)) == ["b.jpg", "d.jpg"]


def test_the_rules_of_the_recycle_bin():
    state = BinState("{v}", 3, None, 0, 100 * GIB, 0)

    def reason(path="C:\\x.jpg", size=1, **changes):
        problem = replace(state, **changes).problem(path, size)
        return problem and problem.reason

    assert reason() is None and reason(size=99 * GIB) is None  # 1 % stays free
    assert reason(size=99 * GIB + 1) == "recycle_bin_full" == reason(size=200 * GIB)
    assert reason(size=99 * GIB, used=1) == "recycle_bin_full"
    assert reason(capacity=GIB, size=GIB - BIN_RESERVE) is None
    assert reason(capacity=GIB, size=GIB - BIN_RESERVE + 1) == "recycle_bin_full"
    assert reason("C:\\" + "x" * 256) is None and reason("C:\\" + "x" * 257) == "path_too_long"
    assert reason("C:\\" + "x" * 254 + "\U0001f600") is None  # 2 characters for Windows
    assert reason("C:\\" + "x" * 255 + "\U0001f600") == "path_too_long"
    assert BinState().problem("C:\\x.jpg", 1).reason == "no_recycle_bin"


def test_a_path_that_is_too_long_for_the_recycle_bin(w):
    deep = w.cam
    while len(str(deep)) < 255:
        deep = deep / ("d" * 40)
    try:
        deep.mkdir(parents=True)
        put(deep / "a.jpg", b"a")
    except OSError:
        pytest.skip("no long paths here")
    cam = index_folder(w.media, w.cam)
    run = w.moved((cam, (deep / "a.jpg").relative_to(w.cam).as_posix()))
    with nothing_deleted(w):
        assert w.transfers.delete_preview(run.id)["refused"][0]["reason"] == "path_too_long"
        w.delete(run)
    assert originals(run) == [("kept", "path_too_long")]


@pytest.mark.parametrize("answer, reason", [
    (Recycling(error="0x80070020"), "recycle_failed"), (Recycling(), "recycle_failed"),
    (Recycling(error="0x80004004", refused="not_recycled"), "no_recycle_bin"),
    (Recycling(error="0x80004004", refused="wrong_file"), "recycle_failed"),
    (Recycling(item=r"C:\$Recycle.Bin\invented.jpg"), "recycle_failed"),
])
def test_windows_does_not_recycle(w, answer, reason):
    cam = w.index_cam(a__jpg=b"a", b__jpg=b"b")
    run = w.moved((cam, "a.jpg"), (cam, "b.jpg"))
    before = w.snapshot()
    w.shell.does = lambda path: answer if path.endswith("a.jpg") else w.shell.recycle(path)
    assert w.delete(run).state == "done"
    assert originals(run) == [("kept", reason), ("recycled", None)] and run.files[0].recycled is None
    assert w.snapshot() == {p: data for p, data in before.items() if str(p) != str(w.cam / "b.jpg")}


@pytest.mark.parametrize("item", ["none", "invented", "another file"])
def test_everything_stops_if_windows_destroyed_a_file(w, item):
    """It reports success all the same: only the recycle bin shows the difference."""
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a", b__jpg=b"b", c__jpg=b"c")
    run = w.moved((cam, "a.jpg"), (cam, "b.jpg"), (cam, "c.jpg"), (phone, RED))
    put(w.shell.folder / "$Rforeign.jpg", b"longer")
    items = {"none": None, "invented": str(w.shell.folder / "$Rx.jpg"), "another file": str(w.shell.folder / "$Rforeign.jpg")}

    def destroy(path):
        if path.endswith("a.jpg"):
            return w.shell.recycle(path)
        os.remove(path)
        return Recycling(items[item])

    w.shell.does = destroy
    deletion = w.delete(run)
    assert (deletion.state, deletion.error) == ("error", "deleted_permanently")
    assert originals(run) == [("recycled", None), ("deleted_permanently", "not_in_recycle_bin"),
                              ("kept", "stopped"), ("kept", "stopped")]
    assert w.names(w.cam) == {"c.jpg": b"c"} and w.names()["b.jpg"] == b"b" and w.phone.sessions == []
    status = run.status()["deletion"]
    assert status["error"] == "deleted_permanently" and status["counts"]["deleted_permanently"] == 1
    end = w.log(run)[-1]
    assert (end["event"], end["state"], end["error"]) == ("delete_end", "error", "deleted_permanently")
    for ask in (lambda: w.transfers.delete(run.id, body([3])), lambda: w.transfers.delete_preview(run.id)):
        with pytest.raises(TransferError) as caught:
            ask()
        assert caught.value.code == "delete_stopped"
    assert (w.cam / "c.jpg").exists()


def test_recycled_although_windows_reports_an_error(w):
    run = w.moved((w.index_cam(a__jpg=b"a"), "a.jpg"))
    w.shell.does = lambda path: replace(w.shell.recycle(path), error="0x80004005")
    assert w.delete(run).state == "done"
    assert originals(run) == [("unconfirmed", "recycle_failed")] and Path(run.files[0].recycled).read_bytes() == b"a"


def test_the_drive_is_unplugged_while_windows_recycles(w):
    cam = w.index_cam(a__jpg=b"a", b__jpg=b"b")
    run = w.moved((cam, "a.jpg"), (cam, "b.jpg"))
    w.shell.does = lambda path: (os.rename(w.cam, w.tmp / "unplugged"), Recycling(error="0x80070015"))[1]
    assert w.delete(run).state == "done"
    assert originals(run) == [("unconfirmed", "source_disconnected"), ("kept", "source_disconnected")]


@pytest.mark.parametrize("place, original", [("find", "kept"), ("delete", "unconfirmed")])
def test_a_bug_stops_everything(w, monkeypatch, place, original):
    def bug(*args):
        raise ZeroDivisionError

    cam = w.index_cam(a__jpg=b"a", b__jpg=b"b")
    run = w.moved((cam, "a.jpg"), (cam, "b.jpg"))
    with nothing_deleted(w):
        monkeypatch.setattr(media_transfer, "_shell_recycle" if place == "delete" else "check_path", bug)
        deletion = w.delete(run)
    assert (deletion.state, deletion.error) == ("error", "unexpected_error")
    assert originals(run) == [(original, "unexpected_error"), ("kept", "stopped")]


# ---------------------------------------------------------------- the real Windows, where it has to refuse
@windows_only
def test_the_guard_stops_windows_from_destroying_a_file(tmp_path):
    """The real IFileOperation, started as if there were no recycle bin. If the answer of the guard got lost (its
    methods need ``this``), the file would be gone."""
    path = put(tmp_path / "Süße Grüße.jpg", b"precious" * 100)
    state = media_transfer._state(os.lstat(path))
    answer = []
    thread = threading.Thread(target=lambda: answer.append(
        media_transfer._shell_recycle(str(path), state, flags=media_transfer.NO_UI)))
    thread.start()
    thread.join(60)
    assert path.read_bytes() == b"precious" * 100 and media_transfer._state(os.lstat(path)) == state
    [done] = answer
    assert (done.refused, done.item) == ("not_recycled", None) and done.error


@windows_only
def test_windows_is_asked_to_recycle_and_nothing_else(tmp_path, monkeypatch):
    """The numbers are those of shellapi.h and shobjidl_core.h. Windows itself is not asked here."""
    calls = []

    class Operation:
        def __getattr__(self, name):
            return lambda *args: calls.append((name, *args))

    comtypes = SimpleNamespace(COINIT_APARTMENTTHREADED=2, CLSCTX_INPROC_SERVER=1, CoInitializeEx=lambda flags: None,
                               CoCreateInstance=lambda *args: Operation())
    guard = SimpleNamespace(done=Recycling("item"))
    monkeypatch.setattr(media_transfer, "_shell", lambda: (comtypes, None, None, lambda path, state: guard, str.upper))
    assert media_transfer._shell_recycle("c:\\a.jpg", ()) == Recycling("item")
    flags = (0x4        # FOF_SILENT
             | 0x10     # FOF_NOCONFIRMATION
             | 0x40     # FOF_ALLOWUNDO
             | 0x400    # FOF_NOERRORUI
             | 0x2000   # FOF_NO_CONNECTED_ELEMENTS
             | 0x80000  # FOFX_RECYCLEONDELETE
             | 0x100000)  # FOFX_EARLYFAILURE
    assert calls == [("SetOperationFlags", flags), ("DeleteItem", "C:\\A.JPG", guard), ("PerformOperations",)]


@windows_only
def test_the_guard_only_lets_the_expected_file_pass(tmp_path):
    """Called the way Windows calls it, without any operation."""
    comtypes, _operation, _interface, Guard, shell_item = media_transfer._shell()
    path, other = put(tmp_path / "a.jpg", b"a").resolve(), put(tmp_path / "b.jpg", b"b").resolve()
    state = media_transfer._state(os.lstat(path))

    def ask(*items, flags=0x80, state=state):
        guard = Guard(str(path), state)
        sink, answers = guard.QueryInterface(Guard._com_interfaces_[0]), []
        for item in items:
            try:
                answers.append(sink.PreDeleteItem(flags, shell_item(str(item))))
            except comtypes.COMError as exc:
                answers.append((hex(wpd.hresult(exc)), guard.done.refused))
        return answers

    assert ask(path) == [0]
    assert ask(path, path) == [0, ("0x80004004", "wrong_file")]  # only one
    assert ask(path, flags=0x7F) == [("0x80004004", "not_recycled")]
    assert ask(other) == [("0x80004004", "wrong_file")]
    assert ask(path, state=(*state[:3], 1)) == [("0x80004004", "wrong_file")]
    link = tmp_path / "link.jpg"
    os.link(path, link)  # the same file, but not the name that was asked for
    assert ask(link.resolve()) == [("0x80004004", "wrong_file")]
    sink = Guard(str(path), state).QueryInterface(Guard._com_interfaces_[0])
    for call in (lambda: sink.PreRenameItem(0, shell_item(str(path)), "x"), lambda: sink.PreNewItem(0, None, "x"),
                 lambda: sink.PreMoveItem(0, shell_item(str(path)), None, "x"),
                 lambda: sink.PreCopyItem(0, shell_item(str(path)), None, "x")):
        with pytest.raises(comtypes.COMError):
            call()
    path.unlink()  # whatever goes wrong in the guard stops Windows as well
    with pytest.raises((comtypes.COMError, OSError)):
        sink.PreDeleteItem(0x80, None)
    assert (sink.StartOperations(), sink.ResetTimer(), sink.UpdateProgress(1, 0)) == (0, 0, 0)


@windows_only
def test_the_settings_of_the_recycle_bin_are_read(tmp_path, monkeypatch):
    values, volume = {"NukeOnDelete": 0, "MaxCapacity": 1000}, []

    def registry(root, key, name):
        if "BitBucket" in key:
            volume.append(key.rpartition("\\")[2])
        return values.get(name)

    path = str(tmp_path / "a.jpg")
    monkeypatch.setattr(media_transfer, "_registry", registry)
    state = media_transfer._bin_state(path)
    assert state.nuke == 0 and state.capacity == 1000 * 1024**2 and state.used >= 0 and state.policy is None
    assert state.drive_type == media_transfer._kernel32.GetDriveTypeW(ctypes.c_wchar_p(path[:3]))
    assert re.fullmatch(r"\{[0-9a-f-]{36}\}", state.volume) and set(volume) == {state.volume}
    for name, value in (("NoRecycleFiles", 1), ("RecycleBinSize", 5)):
        values[name] = value
        assert name in media_transfer._bin_state(path).policy
        assert media_transfer._bin_state(path).problem(path, 1).reason == "no_recycle_bin"
        del values[name]
    assert replace(media_transfer._bin_state(path), drive_type=3, used=0).problem(path, 1) is None
    real, link = media_transfer._bin_folder, str(tmp_path / "link" / "a.jpg")
    monkeypatch.setattr(media_transfer.os.path, "realpath", lambda p: "R:\\a.jpg" if p == link else p)
    for folder in (lambda p: ("S:\\", None),  # subst
                   lambda p: ("R:\\", "{other}") if p == "R:\\a.jpg" else real(path)):  # behind a junction
        monkeypatch.setattr(media_transfer, "_bin_folder", folder)
        assert media_transfer._bin_state(link).volume is None
        assert media_transfer._bin_state(link).problem(link, 1).reason == "no_recycle_bin"
    monkeypatch.setattr(media_transfer, "_bin_folder", real)
    values["NukeOnDelete"] = None
    assert media_transfer._bin_state(path).problem(path, 1).reason == "no_recycle_bin"

    def denied(*args):
        raise PermissionError

    monkeypatch.setattr(media_transfer, "_registry", denied)
    assert media_transfer._bin_state(path).problem(path, 1).reason == "no_recycle_bin"


# ---------------------------------------------------------------- phones: only the right object
@pytest.mark.parametrize("sticky", [False, True])
@pytest.mark.parametrize("shift", SHIFTS[:6])
def test_outdated_object_ids_never_hit_another_file(w, shift, sticky):
    """Plugged in again after checking, and once more after the first file was deleted."""
    phone = w.index_phone()
    run = w.moved((phone, RED), (phone, GREEN))
    w.phone.sticky = sticky
    w.phone.replug(shift)

    def remove(name):
        w.phone.remove(name)
        w.phone.replug(1 + shift % 4)
        return True

    w.phone.on_delete = remove
    others = {path: data for path, data in w.phone.files.items() if path not in (RED, GREEN)}
    assert w.delete(run).state == "done"
    assert w.phone.deleted == w.phone.asked == ["red.jpg", "green.jpg"] and w.phone.files == others
    assert originals(run) == [("deleted", None)] * 2


def test_ids_from_the_run_or_the_index_are_never_used(w, monkeypatch):
    phone = w.index_phone()
    run = w.moved((phone, RED))
    monkeypatch.setattr(w.media, "media_files", None)
    monkeypatch.setattr(w.media, "file_entry", None)
    monkeypatch.setattr(run._origins[phone], "files", None)
    w.phone.listed.clear()
    w.delete(run)
    assert originals(run) == [("deleted", None)]
    assert w.phone.listed.count(f"[{CAMERA}]") == 2  # looked up for deleting, listed again for checking


def test_a_phone_at_another_port_by_now(w):
    """Windows gave it another id: the source the run had does not lead to it any more."""
    run = w.moved((w.index_phone(), RED))
    old, w.phone = w.phone, DeletingPhone(w.phone.files)
    assert old.id == w.phone.id
    old.unplugged = True
    w.media.provider._phones = lambda: [w.phone]
    assert w.delete(run).state == "done"
    assert originals(run) == [("deleted", None)] and w.phone.deleted == ["red.jpg"]
    assert old.sessions == old.asked == [] and RED in old.files


def test_the_file_on_the_phone_has_to_be_the_one_that_was_read(w):
    w.phone.files.update({f"{CAMERA}/{n}.jpg": content(n, 100) for n in ("size", "date", "gone", "nodate")})
    w.phone.mtimes = dict.fromkeys(w.phone.files, MTIME)
    w.phone.update()
    phone = w.index_phone()
    names = [f"{CAMERA}/{n}.jpg" for n in ("size", "date", "gone", "nodate")]
    run = w.moved(*((phone, path) for path in names), (phone, RED))
    w.phone.files[names[0]] = b"shorter"
    w.phone.mtimes[names[1]] += 1
    del w.phone.files[names[2]]
    w.phone.mtimes[names[3]] = None
    w.phone.update()
    before = dict(w.phone.files)
    w.delete(run)
    assert originals(run) == [("kept", "file_changed"), ("kept", "file_changed"), ("kept", "file_missing"),
                              ("kept", "no_date"), ("deleted", None)]
    del before[RED]
    assert w.phone.files == before and w.phone.asked == ["red.jpg"]


@pytest.mark.parametrize("where", ["same folder", "second folder"])
def test_a_twin_on_the_phone(w, where):
    phone = w.index_phone()
    run = w.moved((phone, RED), (phone, GREEN))
    root, folder, *rest = w.phone.listings
    twin = replace(folder.files[0], object_id="twin")
    w.phone.listings = [root, replace(folder, files=[*folder.files, twin]), *rest] if where == "same folder" else [
        root, folder, *rest, FolderListing(CAMERA, "second folder", [twin])]
    w.phone.contents["twin"] = content("red")
    w.phone.on_delete = lambda name: True
    w.delete(run)
    assert w.phone.asked == ["green.jpg"] and originals(run)[0] == ("kept", "ambiguous")


def test_a_folder_that_was_not_listed_completely(w):
    phone = w.index_phone()
    run = w.moved((phone, RED))

    def on_find(name):
        if name == "green.jpg":
            raise OSError("not readable")

    w.phone.on_find = on_find
    with nothing_deleted(w):
        w.delete(run)
    assert originals(run) == [("kept", "ambiguous")]


def test_a_folder_instead_of_the_file(w):
    phone = w.index_phone()
    run = w.moved((phone, RED))
    del w.phone.files[RED]
    w.phone.update()
    w.phone.listings = [*w.phone.listings, FolderListing(RED, "a folder", [])]
    with nothing_deleted(w):
        w.delete(run)
    assert originals(run) == [("kept", "file_missing")]


@pytest.mark.parametrize("reason", ["not_a_file", "unknown_type", "file_changed", "device_error"])
def test_the_session_refuses_the_object(w, reason):
    def refuse_red(name):
        if name == "red.jpg":
            raise wpd.NotDeletedError(reason, "x")
        return w.phone.remove(name)

    phone = w.index_phone()
    run = w.moved((phone, RED), (phone, GREEN))
    w.phone.on_delete = refuse_red
    w.delete(run)
    assert originals(run) == [("kept", reason), ("deleted", None)] and RED in w.phone.files
    assert w.phone.sessions.count("write") == (2 if reason == "device_error" else 1)


# ---------------------------------------------------------------- phones: trouble
def test_unplugged_before_deleting(w):
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a")
    run = w.moved((phone, RED), (phone, GREEN), (cam, "a.jpg"))
    w.phone.unplugged = True
    w.delete(run)
    gone = ("kept", "source_disconnected")
    assert originals(run) == [gone, gone, ("recycled", None)] and w.phone.asked == []
    assert [f.tried for f in run.files] == [True, False, True]
    w.phone.unplugged = False
    w.delete(run, 2)  # it was not tried
    assert originals(run) == [gone, ("deleted", None), ("recycled", None)]


@pytest.mark.parametrize("happened", [False, True])
def test_unplugged_while_deleting(w, happened):
    """Nobody knows whether the phone still did it."""
    def on_delete(name):
        if happened:
            w.phone.remove(name)
        w.phone.unplugged = True
        raise OSError("ERROR_DEVICE_NOT_CONNECTED")

    phone = w.index_phone()
    run = w.moved((phone, RED), (phone, GREEN))
    w.phone.on_delete = on_delete
    deletion = w.delete(run)
    assert deletion.state == "done" and w.phone.asked == ["red.jpg"] and GREEN in w.phone.files
    assert originals(run) == [("unconfirmed", "device_error"), ("kept", "source_disconnected")]


@pytest.mark.parametrize("happened, result", [(False, ("still_there", "device_error")), (True, ("unconfirmed", "gone_after_error"))])
def test_an_error_while_deleting_is_never_repeated_and_never_counts_as_deleted(w, happened, result):
    def on_delete(name):
        if name == "green.jpg" or happened:
            w.phone.remove(name)
        if name == "red.jpg":
            raise OSError("COMError 0x80004005")
        return True

    phone = w.index_phone()
    run = w.moved((phone, RED), (phone, GREEN))
    w.phone.on_delete = on_delete
    w.delete(run)
    assert w.phone.asked == ["red.jpg", "green.jpg"] and originals(run) == [result, ("deleted", None)]
    assert w.phone.sessions == ["write", "write closed", "write", "write closed", "read"]  # a new session and search
    assert w.phone.listed.count(f"[{CAMERA}]") >= 3
    assert [e["original"] for e in events(w, run, "delete")] == ["unconfirmed", "checking"]


@pytest.mark.parametrize("answer", [True, False])
def test_the_phone_only_says_that_it_deleted(w, answer):
    phone = w.index_phone()
    run = w.moved((phone, RED), (phone, GREEN))
    w.phone.on_delete = lambda name: w.phone.remove(name) and answer if name == "green.jpg" else answer
    assert w.delete(run).state == "done"
    assert originals(run) == [("still_there", None), ("deleted", None)]


@pytest.mark.parametrize("trouble", ["unplugged", "listing fails", "incomplete", "folder gone", "changed"])
def test_what_cannot_be_checked_is_not_confirmed(w, trouble, monkeypatch):
    phone = w.index_phone()
    run = w.moved((phone, RED))
    real = Device.children

    def children(self, object_id):
        if type(self) is Device and self.object(object_id) == f"[{CAMERA}]":
            if trouble == "listing fails":
                raise OSError("COMError")
            found = real(self, object_id)
            self.last_failures = int(trouble == "incomplete")
            return found
        return real(self, object_id)

    def on_delete(name):
        w.phone.remove(name)
        if trouble == "folder gone":  # e.g. the SD card
            w.phone.files = {p: d for p, d in w.phone.files.items() if not p.startswith(CAMERA)}
        elif trouble == "changed":
            w.phone.files[RED] = b"another file"
        w.phone.update()
        w.phone.unplugged = trouble == "unplugged"
        return True

    monkeypatch.setattr(Device, "children", children)
    w.phone.on_delete = on_delete
    assert w.delete(run).state == "done"
    reason = {"unplugged": "source_disconnected", "changed": "file_changed"}.get(trouble, "check_failed")
    assert originals(run) == [("unconfirmed", reason)]
    assert events(w, run, "delete_checked")[0]["original"] == "unconfirmed"


class Refused(OSError):
    def __init__(self, code):
        super().__init__(hex(code))
        self.hresult = code - 2**32  # signed, like those of comtypes


@pytest.mark.parametrize("code", sorted(wpd.DELETING_REFUSED), ids=hex)
@pytest.mark.parametrize("when", ["opening", "deleting"])
def test_a_phone_that_does_not_allow_deleting(w, code, when):
    def on_delete(name):
        raise Refused(code)

    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a")
    run = w.moved((phone, RED), (phone, GREEN), (phone, BLUE), (cam, "a.jpg"))
    w.phone.on_delete = on_delete
    w.phone.refuses_to_open = Refused(code) if when == "opening" else None
    before = dict(w.phone.files)
    assert w.delete(run).state == "done"
    assert originals(run) == [("kept", "phone_refuses")] * 3 + [("recycled", None)] and w.phone.files == before
    assert w.phone.asked == (["red.jpg"] if when == "deleting" else []) and w.phone.sessions.count("write") == 1


def test_a_phone_that_only_fails_is_given_up(w):
    def on_delete(name):
        raise OSError("COMError 0x80004005")

    w.phone.files = {f"{CAMERA}/p{i}.jpg": content(f"p{i}", 100) for i in range(DELETE_ERRORS + 2)}
    w.phone.mtimes = dict.fromkeys(w.phone.files, MTIME)
    w.phone.update()
    phone = w.index_phone()
    run = w.moved(*((phone, path) for path in w.phone.files))
    w.phone.on_delete = on_delete
    w.delete(run)
    assert originals(run) == [("still_there", "device_error")] * DELETE_ERRORS + [("kept", "device_error")] * 2
    assert len(w.phone.asked) == DELETE_ERRORS


def test_others_can_use_the_phone_between_two_files(w, monkeypatch):
    monkeypatch.setattr(media_transfer, "TURN", 0.005)
    w.phone.files = {f"{CAMERA}/p{i:02}.jpg": content(f"p{i}", 100) for i in range(30)}
    w.phone.mtimes = dict.fromkeys(w.phone.files, MTIME)
    w.phone.update()
    phone = w.index_phone()
    run = w.moved(*((phone, path) for path in w.phone.files))
    free = set()

    def look():
        while run.deletion is None or not run.deletion.finished:
            if wpd.LOCK.acquire(timeout=0.5):
                free.add(len(w.phone.deleted))
                wpd.LOCK.release()
            time.sleep(0.001)

    w.phone.on_delete = lambda name: (time.sleep(0.005), w.phone.remove(name))[1]
    other = threading.Thread(target=look)
    other.start()
    w.delete(run)
    other.join()
    assert len(w.phone.deleted) == 30 and len(free) > 5
    assert w.phone.sessions == ["write", "write closed", "read"] and w.phone.listed.count(f"[{CAMERA}]") <= 4


# ---------------------------------------------------------------- the log
def test_without_the_log_nothing_starts(w):
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a")
    run = w.moved((phone, RED), (cam, "a.jpg"))
    path = w.transfers.folder / f"{run.id}.jsonl"
    other = media_transfer.RunLog(path, new=False)  # another program has it
    refuse(w, run.id, [1, 2], "log_not_writable", 500)
    other.close()
    os.rename(path, path.with_suffix(".away"))
    refuse(w, run.id, [1, 2], "log_not_writable", 500)
    assert not path.exists() and run.deletion is None and not any(f.tried for f in run.files)


@pytest.mark.parametrize("event, deleted", [("delete_start", 0), ("delete_begin", 1), ("delete", 1)])
@pytest.mark.parametrize("kind", ["phone", "drive"])
def test_deleting_stops_when_the_log_cannot_be_written(w, monkeypatch, kind, event, deleted):
    """With "delete_begin" the line of the second file fails, with "delete" the result of the first one."""
    source = w.index_phone() if kind == "phone" else w.index_cam(a__jpg=b"a", b__jpg=b"b", c__jpg=b"c")
    run = w.moved(*((source, p) for p in ((RED, GREEN, BLUE) if kind == "phone" else ("a.jpg", "b.jpg", "c.jpg"))))
    real, count = os.fsync, itertools.count(1)

    def fsync(fd):
        real(fd)
        if w.log(run)[-1]["event"] == event and next(count) == (2 if event == "delete_begin" else 1):
            raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(media_transfer.os, "fsync", fsync)
    if event == "delete_start":
        return refuse(w, run.id, [1, 2, 3], "log_not_writable", 500)
    deletion = w.delete(run)
    assert (deletion.state, deletion.error) == ("error", "log_not_writable")
    assert len(w.phone.asked if kind == "phone" else w.shell.asked) == deleted
    done = ("deleted", None) if kind == "phone" else ("recycled", None)
    assert originals(run) == [done, ("kept", "stopped"), ("kept", "stopped")]  # the truth is shown all the same


def test_a_deletion_that_broke_off(w):
    """Switched off in the middle: the next start closes the log, and nothing else happens."""
    cam = w.index_cam(a__jpg=b"a")
    run = w.moved((cam, "a.jpg"))
    path = w.transfers.folder / f"{run.id}.jsonl"
    for lines, interrupted in (([], None), (["delete_start", "delete_begin"], True), (["delete_start", "delete_end"], None)):
        if lines:
            run_log = media_transfer.RunLog(path, new=False)
            run_log.add(*({"event": e} for e in lines))
            run_log.close()
        size = path.stat().st_size
        with nothing_deleted(w):
            w.transfers.clean_up()
        if interrupted is None:
            assert path.stat().st_size == size  # closed properly
        else:
            assert (w.log(run)[-1]["event"], w.log(run)[-1]["interrupted"]) == ("closed", interrupted)


# ---------------------------------------------------------------- status, preview and cancelling
def test_deleting_over_the_api(api):
    w = api.w
    phone, cam = w.index_phone(), w.index_cam(a__jpg=b"a" * 100, b__jpg=b"b" * 10)
    w.phone.delivers["green.jpg", 2] = b"!" + content("green", 3000)[1:]
    run = w.moved((phone, RED), (phone, GREEN), (cam, "a.jpg"), (phone, f"{CAMERA}/no.jpg"), (cam, "b.jpg"))
    url = f"/api/media/runs/{run.id}/delete"
    with nothing_deleted(w):
        preview = api.get(url).json()
    assert preview == {
        "run": run.id, "files": 3, "bytes": 5110, "sources": [
            {"source": phone, "name": "Fake Phone", "type": "mtp", "how": "permanent", "files": 1, "bytes": 5000, "numbers": [1]},
            {"source": cam, "name": "cam", "type": "local", "how": "recycle_bin", "files": 2, "bytes": 110, "numbers": [3, 5]}],
        "refused": [{"nr": 2, "name": "green.jpg", "path": GREEN, "source": phone, "source_name": phone, "size": 3000,
                     "reason": "second_read_differs", "detail": ""}]}
    assert w.phone.sessions == []
    assert refusal(api.get("/api/media/runs/" + "0" * 32 + "/delete")) == (404, "unknown_run")
    r = api.post(url, content=body([1, 2]), headers=WRITE_HEADERS)
    assert refusal(r) == (409, "not_deletable") and r.json()["detail"]["files"] == [2]

    revision = api.get("/api/media/runs/current").json()["run"]["revision"]
    gate, deleting = threading.Event(), threading.Event()
    w.phone.on_delete = lambda name: (deleting.set(), gate.wait(10), w.phone.remove(name))[2]
    r = api.post(url, json={"confirm": "LÖSCHEN", "files": [1, 3]}, headers=WRITE_HEADERS)
    assert r.status_code == 202 and r.json()["run"]["id"] == run.id
    assert deleting.wait(10)
    status = api.get("/api/media/runs/current").json()["run"]
    assert status["state"] == "done" and len(json.dumps(status)) < 3000
    deletion = status["deletion"]
    assert (deletion["state"], deletion["phase"], deletion["cancelling"], deletion["files"]) == ("running", "deleting", False, 2)
    assert (deletion["current"]["path"], deletion["files_done"]) == (RED, 0)
    changed = api.get("/api/media/runs/current/files", params={"since": revision}).json()["files"]
    assert {f["nr"]: f["original"] for f in changed} == {1: "deleting", 3: "waiting"}
    assert refusal(api.post(url, content=body([5]), headers=WRITE_HEADERS)) == (409, "delete_running")
    assert refusal(api.post("/api/media/runs", json={"mode": "copy"}, headers=WRITE_HEADERS)) == (409, "delete_running")
    assert refusal(api.get(url)) == (409, "delete_running")
    gate.set()
    w.transfers.wait()
    deletion = api.get("/api/media/runs/current").json()["run"]["deletion"]
    assert (deletion["state"], deletion["files_done"], deletion["bytes_done"], deletion["phase"]) == ("done", 2, 5100, None)
    files = {f["nr"]: f for f in api.get("/api/media/runs/current/files").json()["files"]}
    assert [files[nr]["original"] for nr in range(1, 6)] == ["deleted", None, "recycled", None, None]
    assert files[3]["recycled"].startswith(str(w.shell.folder)) and files[1]["status"] == "copied"
    assert [s["numbers"] for s in api.get(url).json()["sources"]] == [[5]]
    assert '"delete_end"' in api.get(f"/api/media/runs/{run.id}/log").text


def test_a_request_that_is_too_large(api, monkeypatch):
    from sizeseekerweb import media_api

    w = api.w
    run = w.moved((w.index_cam(a__jpg=b"a"), "a.jpg"))
    monkeypatch.setattr(media_api, "MAX_BODY", 20)
    with nothing_deleted(w):
        r = api.post(f"/api/media/runs/{run.id}/delete", content=body([1]), headers=WRITE_HEADERS)
        assert refusal(r) == (413, "invalid_request")


@pytest.mark.parametrize("kind", ["phone", "drive"])
def test_cancelling_after_the_current_file(api, kind):
    w = api.w
    source = w.index_phone() if kind == "phone" else w.index_cam(a__jpg=b"a", b__jpg=b"b")
    run = w.moved(*((source, p) for p in ((RED, GREEN) if kind == "phone" else ("a.jpg", "b.jpg"))))

    def cancel(real):
        def wrapped(name):
            r = api.delete("/api/media/runs/current?now=true", headers=WRITE_HEADERS)
            assert r.json() == {"cancelled": True} and run.status()["deletion"]["cancelling"]
            return real(name)
        return wrapped

    w.phone.on_delete, w.shell.does = cancel(w.phone.remove), cancel(w.shell.recycle)
    deletion = w.delete(run)
    assert (deletion.state, deletion.error) == ("cancelled", None)
    assert originals(run) == [("deleted" if kind == "phone" else "recycled", None), ("kept", "cancelled")]
    assert w.log(run)[-1]["state"] == "cancelled" and w.transfers.cancel() is False
    w.phone.on_delete, w.shell.does = None, w.shell.recycle
    w.delete(run, 2)  # was not tried yet
    assert originals(run)[1][0] in ("deleted", "recycled")


def test_cancelling_while_the_phone_is_busy(w):
    run = w.moved((w.index_phone(), RED))
    with nothing_deleted(w), wpd.LOCK:
        w.transfers.delete(run.id, body([1]))
        time.sleep(0.05)
        w.transfers.cancel()
        w.transfers._thread.join(0.5)
    assert originals(run) == [("kept", "cancelled")] and not run.files[0].tried and w.phone.sessions == []


# ---------------------------------------------------------------- who can write to a phone
def test_only_deleting_opens_a_session_that_can_write(w):
    phone = w.index_phone()
    w.previews.start(phone)
    w.previews.wait()
    w.plan((phone, RED))
    w.run("copy")
    run = w.run("move")
    w.transfers.delete_preview(run.id)
    assert "read" in w.phone.sessions and "write" not in w.phone.sessions
    w.delete(run)
    assert "write" in w.phone.sessions


def test_the_code_that_can_write_to_a_phone_is_where_it_belongs():
    found = {}
    for path in Path(sizeseekerweb.__file__).parent.glob("*.py"):
        text = path.read_text("utf-8")
        for word in ("GENERIC_WRITE", "__com_Delete", "open_for_deleting(", "open_for_delete()", "DeletingDevice(",
                     "delete_object(", "_shell_recycle("):
            if word in text:
                found.setdefault(word, {})[path.stem] = text.count(word)
    assert found == {"GENERIC_WRITE": {"wpd": 2}, "__com_Delete": {"wpd": 1}, "DeletingDevice(": {"wpd": 2},
                     "open_for_deleting(": {"wpd": 1, "media_sources": 1},
                     "open_for_delete()": {"media_transfer": 1},
                     "delete_object(": {"wpd": 1, "media_transfer": 1},
                     "_shell_recycle(": {"media_transfer": 3}}


# ---------------------------------------------------------------- wpd itself, without any device
class Com:
    """The real COM objects of Windows for lists and values, a made-up phone behind a real interface.

    ``opened``: the access asked for, once per session. ``calls``: what Delete() got.
    """

    def __init__(self, monkeypatch):
        import comtypes

        self.opened, self.calls = [], []
        self.device = {6: "MTP: 1.00", 8: "Model", 9: "123"}
        self.objects = {"o1": ["red.jpg", 5000, 45000.5, wpd.CT_IMAGE]}
        self.answer = lambda: (0, [0])
        api, types = wpd._api()[2:]
        real_create = wpd._create
        com = self

        class Content(comtypes.COMObject):
            _com_interfaces_ = [api.IPortableDeviceContent]

            def Delete(self, this, options, objects, results):
                com.calls.append((options, wpd._items(objects)))
                code, codes = com.answer()
                if codes is not None:
                    listed = real_create(types.PortableDevicePropVariantCollection, api.IPortableDevicePropVariantCollection)
                    for value in codes:
                        pv = api.tag_inner_PROPVARIANT()
                        pv.vt = wpd.VT_ERROR if isinstance(value, int) else 3
                        getattr(pv, wpd._UNION).scode = value if isinstance(value, int) else 0
                        listed.Add(ctypes.byref(pv))
                    results[0] = listed
                return code

        content = Content()
        pointer = content.QueryInterface(api.IPortableDeviceContent)
        properties = SimpleNamespace(GetValues=self.values)
        fake = SimpleNamespace(
            Open=lambda device_id, info: self.opened.append(
                info.GetUnsignedIntegerValue(ctypes.byref(wpd._key(wpd.CLIENT_INFO_FMTID, 9)))),
            Close=lambda: None,
            Content=lambda: SimpleNamespace(
                Properties=lambda: properties,
                _IPortableDeviceContent__com_Delete=pointer._IPortableDeviceContent__com_Delete))
        self.new_values = lambda: real_create(types.PortableDeviceValues, api.IPortableDeviceValues)
        monkeypatch.setattr(wpd, "_create", lambda cls, interface: fake if cls is api.PortableDevice
                            else real_create(cls, interface))

    def values(self, object_id, keys):
        values = self.new_values()
        if object_id == wpd.ROOT:
            for pid, text in self.device.items():
                values.SetStringValue(ctypes.byref(wpd._key(wpd.DEVICE_FMTID, pid)), text)
            return values
        name, size, date, kind = self.objects[object_id]
        values.SetStringValue(ctypes.byref(wpd._key(wpd.OBJECT_FMTID, 12)), name)
        if size is not None:
            values.SetUnsignedLargeIntegerValue(ctypes.byref(wpd._key(wpd.OBJECT_FMTID, 11)), size)
        if date is not None:
            pv = wpd._api()[2].tag_inner_PROPVARIANT()
            pv.vt = wpd.VT_DATE
            getattr(pv, wpd._UNION).date = date
            values.SetValue(ctypes.byref(wpd._key(wpd.OBJECT_FMTID, 19)), ctypes.byref(pv))
        if kind is not None:
            values.SetGuidValue(ctypes.byref(wpd._key(wpd.OBJECT_FMTID, 7)), ctypes.byref(wpd._api()[0].GUID(kind)))
        return values


@pytest.fixture
def com(monkeypatch):
    if not wpd.available():
        pytest.skip("no Windows Portable Devices")
    wpd._init_thread()
    try:
        wpd._one_object("x")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no Windows Portable Devices: {exc}")
    return Com(monkeypatch)


def test_a_list_with_one_object_id(com):
    for object_id in ("o1", "oÄ😀", "x" * 5000):
        assert wpd._items(wpd._one_object(object_id)) == [(wpd.VT_LPWSTR, object_id)]


def test_reading_sessions_only_ask_for_reading(com):
    with wpd.open_device("id") as dev:
        assert com.opened == [0x80000000] and not hasattr(dev, "delete_object")
    source = MtpSource(wpd.DeviceInfo("id", "Phone", "m", "Model", "MTP: 1.00", "123", 10, 5))
    com.opened.clear()
    with source.open() as dev:
        assert com.opened == [0x80000000] and type(dev) is wpd.Device
    com.opened.clear()
    with source.open_for_delete() as dev:
        assert com.opened == [0x80000000, 0xC0000000] and type(dev) is wpd.DeletingDevice
    assert dev._device is None and com.calls == []


@pytest.mark.parametrize("protocol", ["MSC:", "", "PTP: 1.0", "UMTP"])
def test_usb_drives_are_never_opened_for_writing(com, protocol):
    com.device[6] = protocol
    with pytest.raises(OSError, match="not an MTP device"), wpd.open_for_deleting("usb"):
        pass
    assert com.opened == [0x80000000]


@pytest.mark.parametrize("pid, value", [(8, "Other"), (9, "456"), (9, "")])
def test_another_phone_with_the_same_id(com, pid, value):
    source = MtpSource(wpd.DeviceInfo("id", "Phone", "m", "Model", "MTP: 1.00", "123", 10, 5))
    com.device[pid] = value
    with pytest.raises(OSError, match="another phone"), source.open_for_delete():
        pass


def test_one_object_is_deleted_without_recursion(com):
    with wpd.open_for_deleting("id") as dev:
        assert dev.delete_object("o1", dev.object_info("o1")) is True
    assert com.calls == [(0, [(wpd.VT_LPWSTR, "o1")])]


@pytest.mark.parametrize("change, reason", [
    (dict(kind=wpd.CT_FOLDER), "not_a_file"), (dict(kind=wpd.CT_FUNCTIONAL), "not_a_file"), (dict(kind=None), "unknown_type"),
    (dict(kind="{28D8D31E-249C-454E-AABC-34883168E634}"), "unknown_type"),  # WPD_CONTENT_TYPE_UNSPECIFIED
    (dict(name="blue.jpg"), "file_changed"), (dict(size=5001), "file_changed"), (dict(size=None), "file_changed"),
    (dict(date=45000.6), "file_changed"), (dict(date=None), "file_changed"), (None, "device_error"),
])
def test_what_is_not_the_expected_file_is_not_deleted(com, change, reason):
    """The id belongs to something else since it was looked up."""
    with wpd.open_for_deleting("id") as dev:
        expected = dev.object_info("o1")
        if change is None:
            del com.objects["o1"]
        else:
            com.objects["o1"] = [change.get(key, old) for key, old in zip(("name", "size", "date", "kind"), com.objects["o1"])]
        with pytest.raises(wpd.NotDeletedError) as caught:
            dev.delete_object("o1", expected)
        assert caught.value.reason == reason
        with pytest.raises(wpd.NotDeletedError, match="not_a_file"):
            dev.delete_object(wpd.ROOT, expected)
    assert com.calls == []


@pytest.mark.parametrize("code, codes, result", [
    (0, [0], True), (0, None, False), (0, [], False), (0, [0, 0], False), (0, ["?"], False), (1, [0], False), (1, None, False),
    (0, [-2147024891], 0x80070005), (1, [-2147467259], 0x80004005), (1, [0, -2147467259], 0x80004005),
    (-2147024891, None, 0x80070005), (-2147467259, [0], 0x80004005),
])
def test_the_answer_for_the_object_counts(com, code, codes, result):
    com.answer = lambda: (code, codes)
    with wpd.open_for_deleting("id") as dev:
        expected = dev.object_info("o1")
        if isinstance(result, bool):
            assert dev.delete_object("o1", expected) is result
        else:
            with pytest.raises(Exception) as caught:
                dev.delete_object("o1", expected)
            assert not isinstance(caught.value, wpd.NotDeletedError) and wpd.hresult(caught.value) == result
    assert len(com.calls) == 1


def test_nothing_is_left_behind(w):
    """No file of these tests gets out of tmp_path."""
    run = w.moved((w.index_cam(a__jpg=b"a"), "a.jpg"))
    w.delete(run)
    assert Path(run.files[0].recycled).is_relative_to(w.tmp)
    shutil.rmtree(w.shell.folder)
