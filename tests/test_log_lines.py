"""Expected errors are one short line with path and code, everything else keeps its traceback."""

import logging
import subprocess
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from sizeseekerweb import wpd
from sizeseekerweb.media_preview import DeviceError, NoPreviewError
from sizeseekerweb.media_sources import FileItem, FolderListing, MtpSource
from sizeseekerweb.system import one_line

from .test_media_index import MTIME, index_folder
from .test_media_preview import (  # noqa: F401
    FAKE_TOOLS,
    PHOTO,
    VIDEO,
    FakeDevice,
    gallery,
    phone_setup,
    previews_for,
)

LOCKED = -2147213303   # 0x80042009 the way comtypes reports it
E_FAIL = -2147467259   # 0x80004005
OTHER = -2147024726    # 0x800700AA
PHOTO_PATH = "Phone/DCIM/Camera/20250131_142205.jpg"
EVIL = "a\n2026-01-01 00:00:00 ERROR fake\r\x1b[31m\x85 b"


class ComError(Exception):
    def __init__(self, hresult):
        super().__init__(hresult, "text", None)
        self.hresult = hresult


def lines(caplog) -> list[str]:
    """Every log line as the log file would show it, tracebacks included."""
    formatter = logging.Formatter("%(message)s")
    return [line for record in caplog.records for line in formatter.format(record).splitlines()]


@pytest.fixture(autouse=True)
def info(caplog):
    caplog.set_level(logging.INFO)


def test_one_line():
    assert one_line("DCIM/Übung 1 – 漢字.jpg") == "DCIM/Übung 1 – 漢字.jpg"
    assert one_line("a\r\nb\tc\x00\x1b\x85  ‮\ud800") == (
        "a\\r\\nb\\tc\\x00\\x1b\\x85\\u2028\\u2029\\u202e\\ud800")
    assert len(one_line(EVIL).splitlines()) == 1


def test_hresult_is_unsigned():
    assert wpd.hresult(ComError(LOCKED)) == 0x80042009 and wpd.hresult(ComError(E_FAIL)) == 0x80004005
    assert wpd.hresult(ValueError("x")) is None
    if sys.platform == "win32":
        from comtypes import COMError

        assert wpd.hresult(COMError(LOCKED, "text", (None,) * 5)) == 0x80042009


# ---------------------------------------------------------------- folders of a phone
def walk(monkeypatch, name, error):
    """The real walk over a fake device: DCIM with a.jpg, and the folder ``name`` that cannot be listed."""
    def item(object_id, title, is_folder):
        return SimpleNamespace(id=object_id, name=title, size=5, modified=MTIME, is_folder=is_folder)

    tree = {wpd.ROOT: [item("s", "Storage", True)],
            "s": [item("bad", name, True), item("d", "DCIM", True)],
            "d": [item("a", "a.jpg", False)]}

    class Device:
        last_failures = 0

        def children(self, object_id):
            if object_id == "bad":
                raise error
            return tree[object_id]

    @contextmanager
    def open_device(_device_id):
        yield Device()

    monkeypatch.setattr(wpd, "open_device", open_device)
    source = MtpSource(wpd.DeviceInfo("id", "Phone", "m", "m", "MTP: 1.00", "1", 10, 5))
    return {listing.path: (listing.error, [f.name for f in listing.files]) for listing in source.walk()}


def test_locked_phone_folder_is_one_line_with_path_and_code(monkeypatch, caplog):
    found = walk(monkeypatch, "snapshot", ComError(LOCKED))
    assert found["Storage/snapshot"] == (True, []) and found["Storage/DCIM"] == (False, ["a.jpg"])
    assert lines(caplog) == ["MTP folder not readable: Storage/snapshot (0x80042009)"]


def test_other_folder_errors_keep_their_traceback(monkeypatch, caplog):
    for error in (ComError(OTHER), ComError(E_FAIL), RuntimeError("0x80042009")):
        caplog.clear()
        assert walk(monkeypatch, "snapshot", error)["Storage/snapshot"][0] is True
        [record] = caplog.records
        assert "Storage/snapshot" in record.getMessage() and record.exc_info[1] is error
        assert "Traceback (most recent call last):" in lines(caplog)


def test_folder_names_cannot_add_log_lines(monkeypatch, caplog):
    walk(monkeypatch, EVIL, ComError(LOCKED))
    [line] = lines(caplog)
    assert line.startswith("MTP folder not readable: Storage/a\\n2026") and line.endswith("b (0x80042009)")
    caplog.clear()
    walk(monkeypatch, EVIL, ComError(OTHER))
    assert len(caplog.records[0].getMessage().splitlines()) == 1


# ---------------------------------------------------------------- files of a phone
def fail_thumbnails(s, monkeypatch, error, only=None):
    """``only`` this object, after the phone has delivered another one, or all of them."""
    real = FakeDevice.thumbnail

    def thumbnail(self, object_id):
        if only is None or object_id == only:
            raise error
        return real(self, object_id)

    if only:
        s.previews.thumb(s.phone.id, "Phone/DCIM/Camera/20240101_080000.mp4")
    monkeypatch.setattr(FakeDevice, "thumbnail", thumbnail)


def test_file_without_device_thumbnail_is_one_line(phone_setup, monkeypatch, caplog):  # noqa: F811
    s = phone_setup
    s.phone.thumbs.clear()
    with pytest.raises(NoPreviewError):
        s.previews.thumb(s.phone.id, PHOTO_PATH)
    assert lines(caplog) == [f"no preview from the device for {PHOTO_PATH} (no_thumbnail)"]
    caplog.clear()
    with pytest.raises(NoPreviewError):
        s.previews.thumb(s.phone.id, PHOTO_PATH)  # remembered: not logged again
    assert lines(caplog) == []


@pytest.mark.parametrize("code, only, text, error", [
    (E_FAIL, "o1", "0x80004005", NoPreviewError), (LOCKED, None, "0x80042009", DeviceError)])
def test_known_thumbnail_errors_are_one_line(phone_setup, monkeypatch, caplog, code, only, text, error):  # noqa: F811
    s = phone_setup
    fail_thumbnails(s, monkeypatch, ComError(code), only)
    with pytest.raises(error):
        s.previews.thumb(s.phone.id, PHOTO_PATH)
    assert lines(caplog) == [f"no preview from the device for {PHOTO_PATH} ({text})"]


def test_a_phone_that_lists_nothing_is_one_line(phone_setup, monkeypatch, caplog):  # noqa: F811
    s = phone_setup

    def object_info(self, object_id):
        raise ComError(LOCKED)

    monkeypatch.setattr(FakeDevice, "object_info", object_info)
    with pytest.raises(DeviceError):
        s.previews.thumb(s.phone.id, PHOTO_PATH)
    assert lines(caplog) == [f"no preview from the device for {PHOTO_PATH} (the phone shows no storage)"]


def test_unknown_thumbnail_errors_keep_their_traceback(phone_setup, monkeypatch, caplog):  # noqa: F811
    s = phone_setup
    error = ComError(OTHER)
    fail_thumbnails(s, monkeypatch, error, "o1")
    with pytest.raises(NoPreviewError):
        s.previews.thumb(s.phone.id, PHOTO_PATH)
    [record] = caplog.records
    assert PHOTO_PATH in record.getMessage() and record.exc_info[1] is error
    assert "Traceback (most recent call last):" in lines(caplog)


def test_unusable_thm_names_the_thm(phone_setup, monkeypatch, caplog):  # noqa: F811
    s = phone_setup
    real = FakeDevice.read

    def read(self, object_id, chunk=1024, limit=None):
        if object_id == "g2":
            raise ComError(E_FAIL)
        return real(self, object_id, chunk, limit)

    monkeypatch.setattr(FakeDevice, "read", read)
    assert s.previews.thumb(s.phone.id, "Phone/DCIM/GoPro/GX010007.MP4")  # the device's own thumbnail
    assert lines(caplog) == ["no preview from the device for Phone/DCIM/GoPro/GX010007.THM (0x80004005)",
                             "unusable THM next to Phone/DCIM/GoPro/GX010007.MP4"]


def test_file_names_cannot_add_log_lines(phone_setup, caplog):  # noqa: F811
    s = phone_setup
    s.phone.listings = [FolderListing("", None, []), FolderListing("D", "d", [
        FileItem(f"{EVIL}.jpg", len(PHOTO), MTIME, "o1"), FileItem(f"{EVIL}.mp4", len(VIDEO), MTIME, "o3")])]
    s.phone.thumbs.clear()
    s.phone.name = EVIL
    s.media.start(s.phone.id)
    s.media.wait()
    caplog.clear()
    s.previews.start(s.phone.id)
    s.previews.wait()
    assert s.previews.status()["run"]["errors"] == 2
    assert len(lines(caplog)) == 3 and all("fake" in line for line in lines(caplog))  # two files, the summary


# ---------------------------------------------------------------- tiles of local files
def test_unexpected_tile_errors_keep_their_traceback(media, gallery, monkeypatch, caplog):  # noqa: F811
    previews = previews_for(media)
    source_id = index_folder(media, gallery)
    error = RuntimeError("surprise")

    def broken(*_args):
        raise error

    monkeypatch.setattr(previews, "_local_thumb", broken)
    caplog.clear()
    previews.start(source_id)
    previews.wait()
    failed = [r for r in caplog.records if r.exc_info]
    assert len(failed) == 5 and all(r.exc_info[1] is error for r in failed)
    assert "tile of DCIM/Camera/20250131_142205.jpg failed" in [r.getMessage() for r in failed]


def test_ffmpeg_output_stays_on_one_line(media, gallery, caplog):  # noqa: F811
    def runner(args, timeout):
        return subprocess.CompletedProcess(args, 1, b"", b"first\r\nsecond\n")

    previews = previews_for(media, FAKE_TOOLS, runner)
    source_id = index_folder(media, gallery)
    caplog.clear()
    with pytest.raises(NoPreviewError):
        previews.thumb(source_id, "DCIM/Camera/20240101_080000.mp4")
    assert lines(caplog) == ["ffmpeg failed for DCIM/Camera/20240101_080000.mp4 (1): first\\r\\nsecond"]
