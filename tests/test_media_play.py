"""Watching videos: in the page, from a phone after one transfer, and in the default program of Windows.

``os.startfile`` is replaced in every test here: nothing is ever really opened.
"""

import os
import sys

import pytest

from sizeseekerweb import system
from sizeseekerweb.media_names import MEDIA_VIDEO_EXTENSIONS

from .test_media_preview import put
from .test_network_paths import NETWORK_PATHS, NOT_ON_A_DRIVE, disk  # noqa: F401 - fixture

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows paths")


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
