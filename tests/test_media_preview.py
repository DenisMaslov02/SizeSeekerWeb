import io
import logging
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from sizeseekerweb import media_preview, wpd
from sizeseekerweb.media_index import MediaIndexManager
from sizeseekerweb.media_preview import (
    FRAME_COUNT,
    MTP_BYTES_PER_SECOND,
    CacheLockedError,
    FfmpegMissingError,
    IndexOutdatedError,
    InsufficientSpaceError,
    NoPreviewError,
    NotCachedError,
    PreviewManager,
    PreviewsBusyError,
    Tools,
    WrongKindError,
    cache_key,
    find_tools,
    frame_command,
    frame_times,
    last_frame_command,
    probe_command,
    tile_time,
    tool_dirs,
)
from sizeseekerweb.media_sources import FileItem, FolderListing

from .test_media_index import MTIME, FakeMtpSource, index_folder, phone_registry

FAKE_TOOLS = Tools("ffmpeg", "ffprobe", "test", "path", "LGPL")
REAL_TOOLS = find_tools()
needs_ffmpeg = pytest.mark.skipif(not REAL_TOOLS.available, reason="ffmpeg not found")


def jpeg_bytes(size=(64, 48), color=(255, 0, 0), orientation=None) -> bytes:
    out = io.BytesIO()
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    Image.new("RGB", size, color).save(out, "JPEG", exif=exif)
    return out.getvalue()


def put(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def image_of(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


class FakeRunner:
    """Stands in for ffmpeg/ffprobe: records every command, writes a small JPEG."""

    def __init__(self, duration=12.0, returncode=0, gate=None):
        self.calls, self.duration, self.returncode, self.gate = [], duration, returncode, gate
        self.started = threading.Event()

    def __call__(self, args, timeout):
        self.calls.append(list(args))
        if args[0] == "ffprobe":
            return subprocess.CompletedProcess(args, 0, f"{self.duration}\n".encode(), b"")
        self.started.set()
        if self.gate is not None:
            self.gate.wait(10)
        if self.returncode == 0:
            Image.new("RGB", (32, 18), (0, 0, 255)).save(args[-1], "JPEG")
        return subprocess.CompletedProcess(args, self.returncode, b"", b"broken")

    def frame_inputs(self):
        return [c[c.index("-i") + 1] for c in self.calls if c[0] == "ffmpeg"]

    def probe_inputs(self):
        return [c[-1] for c in self.calls if c[0] == "ffprobe"]


@pytest.fixture
def gallery(tmp_path):
    """
    cam/DCIM/100GOPRO/  GX010141.MP4 + GX010141.THM (red JPEG) + GL010141.LRV,  GX010142.MP4 + GL010142.LRV
    cam/DCIM/Camera/    20250131_142205.jpg (400x300, EXIF "rotate 90"), 20250131_142206.heic, 20240101_080000.mp4
    """
    root = tmp_path / "cam"
    gopro = root / "DCIM" / "100GOPRO"
    put(gopro / "GX010141.MP4", b"x" * 500)
    put(gopro / "GX010141.THM", jpeg_bytes((160, 120), (255, 0, 0)))
    put(gopro / "GL010141.LRV", b"l" * 50)
    put(gopro / "GX010142.MP4", b"y" * 300)
    put(gopro / "GL010142.LRV", b"m" * 40)
    camera = root / "DCIM" / "Camera"
    put(camera / "20250131_142205.jpg", jpeg_bytes((400, 300), (0, 255, 0), orientation=6))
    put(camera / "20250131_142206.heic", b"ftypheic" * 20)
    put(camera / "20240101_080000.mp4", b"z" * 900)
    return root


def previews_for(media, tools=Tools(), runner=None, auto=False) -> PreviewManager:
    return PreviewManager(media, tools=tools, runner=runner, auto=auto)


@pytest.fixture
def local(media, gallery):
    """(previews without ffmpeg, source id) of the indexed gallery."""
    previews = previews_for(media)
    return previews, index_folder(media, gallery)


def wait_for_run(previews, timeout=10) -> None:
    """The index hook starts the run in the index thread, just after media.wait() returns."""
    deadline = time.time() + timeout
    while previews.run is None and time.time() < deadline:
        time.sleep(0.01)
    assert previews.run is not None
    previews.wait()


def snapshot(root: Path) -> dict:
    return {p.relative_to(root): (p.read_bytes() if p.is_file() else None) for p in root.rglob("*")}


# ---------------------------------------------------------------- commands
def test_frame_times_are_evenly_spread():
    assert frame_times(12.0) == [1.0, 3.0, 5.0, 7.0, 9.0, 11.0]
    assert frame_times(6.0, 3) == [1.0, 3.0, 5.0]
    assert len(frame_times(1.0)) == FRAME_COUNT == 6


def test_tile_time():
    assert tile_time(None) == 0.0 and tile_time(0) == 0.0
    assert tile_time(10.0) == 1.0 and tile_time(3600.0) == 5.0


def test_frame_command_seeks_before_the_input_and_writes_one_jpeg():
    cmd = frame_command("ffmpeg.exe", r"J:\DCIM\GX010141.MP4", 7.25, 320, r"C:\data\media\cache\x.part")
    assert cmd[0] == "ffmpeg.exe" and cmd[-1] == r"C:\data\media\cache\x.part"
    assert cmd.index("-ss") < cmd.index("-i")
    assert cmd[cmd.index("-ss") + 1] == "7.250"
    assert cmd[cmd.index("-i") + 1] == r"J:\DCIM\GX010141.MP4"
    assert cmd[cmd.index("-frames:v") + 1] == "1"
    assert cmd[cmd.index("-c:v") + 1] == "mjpeg"
    assert cmd[cmd.index("-protocol_whitelist") + 1] == "file"
    assert "320" in cmd[cmd.index("-vf") + 1]
    assert cmd.count(r"J:\DCIM\GX010141.MP4") == 1  # the source is only an input
    assert "-nostdin" in cmd and "-y" in cmd
    assert frame_command("f", "in", -3, 10, "out")[frame_command("f", "in", -3, 10, "out").index("-ss") + 1] == "0.000"


def test_last_frame_command_takes_the_frame_shown_at_that_time():
    cmd = last_frame_command("ffmpeg.exe", r"J:\DCIM\20251028_120156.mp4", 1.095092, 1280, r"C:\data\x.part")
    assert cmd[0] == "ffmpeg.exe" and cmd[-1] == r"C:\data\x.part"
    assert cmd.index("-ss") < cmd.index("-t") < cmd.index("-i")
    # every frame of the second up to 1.095 s (and a little more, for one just at that time), the last one stays
    assert (cmd[cmd.index("-ss") + 1], cmd[cmd.index("-t") + 1]) == ("0.095", "1.001")
    assert "-frames:v" not in cmd and cmd[cmd.index("-update") + 1] == "1"
    assert cmd[cmd.index("-i") + 1] == r"J:\DCIM\20251028_120156.mp4"
    assert cmd.count(r"J:\DCIM\20251028_120156.mp4") == 1  # the source is only an input
    assert cmd[cmd.index("-protocol_whitelist") + 1] == "file" and cmd[cmd.index("-c:v") + 1] == "mjpeg"
    assert "1280" in cmd[cmd.index("-vf") + 1] and "-nostdin" in cmd and "-y" in cmd
    short = last_frame_command("f", "in", 0.366667, 10, "out")
    assert (short[short.index("-ss") + 1], short[short.index("-t") + 1]) == ("0.000", "0.368")


def test_probe_command():
    cmd = probe_command("ffprobe.exe", r"J:\a.mp4")
    assert cmd[0] == "ffprobe.exe" and cmd[-1] == r"J:\a.mp4"
    assert "format=duration" in cmd and cmd[cmd.index("-protocol_whitelist") + 1] == "file"


def test_run_tool_has_no_window_and_a_time_limit(monkeypatch):
    started = []

    class Recorded(subprocess.Popen):
        def __init__(self, args, **kwargs):
            started.append((self, kwargs))
            super().__init__(args, **kwargs)

    monkeypatch.setattr(media_preview.subprocess, "Popen", Recorded)
    python = sys._base_executable  # not the launcher of a venv, which starts a second process
    result = media_preview.run_tool(
        [python, "-c", "import sys; print(1); print(sys.stdin.read(), file=sys.stderr); sys.exit(3)"], 30)
    assert (result.returncode, result.stdout.strip(), result.stderr.strip()) == (3, b"1", b"")
    [(_process, options)] = started
    assert options.get("shell", False) is False and options["stdin"] == subprocess.DEVNULL
    if os.name == "nt":
        assert options["creationflags"] & media_preview.CREATE_NO_WINDOW

    assert media_preview.run_tool([python, "-c", "import time; time.sleep(60)"], 0.3) is None
    assert started[1][0].returncode is not None  # ended, not left behind

    assert media_preview.run_tool(["no-such-program-sizeseeker"], 1) is None


def test_cache_key_depends_on_the_content():
    base = cache_key("dir-1", "DCIM/a.jpg", 100, 1000.0, "thumb")
    assert base == cache_key("dir-1", "DCIM/a.jpg", 100, 1000.0, "thumb")
    others = {
        cache_key("dir-1", "DCIM/a.jpg", 101, 1000.0, "thumb"),   # size
        cache_key("dir-1", "DCIM/a.jpg", 100, 1000.5, "thumb"),   # mtime
        cache_key("dir-1", "DCIM/a.jpg", 100, 1000.0, "view"),    # kind
        cache_key("dir-1", "DCIM/b.jpg", 100, 1000.0, "thumb"),   # path
        cache_key("dir-2", "DCIM/a.jpg", 100, 1000.0, "thumb"),   # source
        cache_key("dir-1", "DCIM/a.jpg", 100, None, "thumb"),
    }
    assert base not in others and len(others) == 6
    assert len(base) == 40 and all(c in "0123456789abcdef" for c in base)


# ---------------------------------------------------------------- finding ffmpeg
def fake_exes(folder: Path) -> Path:
    exe = ".exe" if os.name == "nt" else ""
    put(folder / f"ffmpeg{exe}", b"")
    put(folder / f"ffprobe{exe}", b"")
    return folder


def test_find_tools_prefers_bundled_then_repo_then_path(tmp_path):
    bundled, repo = fake_exes(tmp_path / "bundled"), fake_exes(tmp_path / "repo")
    version = lambda exe: ("9.1", "LGPL")  # noqa: E731
    on_path = {"ffmpeg": "C:/path/ffmpeg.exe", "ffprobe": "C:/path/ffprobe.exe"}.get
    found = find_tools([("bundled", bundled), ("repo", repo)], which=on_path, version=version)
    assert found.origin == "bundled" and Path(found.ffmpeg).parent == bundled and found.available
    assert (found.version, found.license) == ("9.1", "LGPL")
    found = find_tools([("bundled", tmp_path / "nothing"), ("repo", repo)], which=on_path, version=version)
    assert found.origin == "repo" and Path(found.ffprobe).parent == repo
    found = find_tools([("repo", tmp_path / "nothing")], which=on_path, version=version)
    assert found.origin == "path" and found.ffmpeg == "C:/path/ffmpeg.exe"


def test_find_tools_without_ffmpeg(tmp_path):
    assert find_tools([("repo", tmp_path)], which=lambda name: None).available is False
    half = tmp_path / "half"
    put(half / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg"), b"")  # ffprobe missing
    assert find_tools([("repo", half)], which=lambda name: None).available is False
    broken = fake_exes(tmp_path / "broken")
    assert find_tools([("repo", broken)], which=lambda n: None, version=lambda exe: None) == Tools()


def test_tool_dirs_of_the_installed_app(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "_internal"), raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "SizeSeekerWeb.exe"))
    dirs = tool_dirs()
    assert dirs[0] == ("bundled", tmp_path / "_internal" / "ffmpeg")
    assert dirs[1] == ("bundled", tmp_path.resolve() / "ffmpeg")
    assert dirs[-1][0] == "repo"


def test_ffmpeg_version_and_license(monkeypatch):
    text = b"ffmpeg version n9.1-7-gb19b76de55-20261130 Copyright\nconfiguration: --enable-version3 --enable-libdav1d\n"
    monkeypatch.setattr(media_preview, "run_tool", lambda args, timeout: subprocess.CompletedProcess(args, 0, text, b""))
    assert media_preview.ffmpeg_version("ffmpeg") == ("n9.1-7-gb19b76de55-20261130", "LGPL")
    gpl = text.replace(b"--enable-version3", b"--enable-gpl --enable-version3")
    monkeypatch.setattr(media_preview, "run_tool", lambda args, timeout: subprocess.CompletedProcess(args, 0, gpl, b""))
    assert media_preview.ffmpeg_version("ffmpeg")[1] == "GPL"
    monkeypatch.setattr(media_preview, "run_tool", lambda args, timeout: None)
    assert media_preview.ffmpeg_version("ffmpeg") is None


# ---------------------------------------------------------------- images
def test_image_tile_is_upright_and_small(local):
    previews, source_id = local
    key, data = previews.thumb(source_id, "DCIM/Camera/20250131_142205.jpg")
    img = image_of(data)
    assert img.format == "JPEG" and img.size == (240, 320)  # 400x300, rotated by EXIF
    assert previews.cache.path(key).is_file() and previews.cache.path(key).parent == previews.media.base / "cache"
    assert previews.thumb(source_id, "DCIM/Camera/20250131_142205.jpg") == (key, data)


def test_large_view_of_an_image(media, tmp_path):
    put(tmp_path / "pics" / "wide.png", b"")
    Image.new("RGBA", (4000, 1000), (0, 0, 255, 128)).save(tmp_path / "pics" / "wide.png")
    previews = previews_for(media)
    source_id = index_folder(media, tmp_path / "pics")
    _key, data = previews.view(source_id, "wide.png")
    assert image_of(data).size == (1600, 400) and image_of(data).mode == "RGB"
    assert image_of(previews.thumb(source_id, "wide.png")[1]).size == (320, 80)


def test_view_and_frames_check_the_kind(local):
    previews, source_id = local
    with pytest.raises(WrongKindError):
        previews.view(source_id, "DCIM/100GOPRO/GX010141.MP4")
    with pytest.raises(WrongKindError):
        previews.frames(source_id, "DCIM/Camera/20250131_142205.jpg")


def test_heic_gets_a_placeholder_and_is_not_retried(local, monkeypatch):
    previews, source_id = local
    path = "DCIM/Camera/20250131_142206.heic"
    with pytest.raises(NoPreviewError) as caught:
        previews.thumb(source_id, path)
    assert caught.value.reason == "unsupported_format"
    calls = []
    monkeypatch.setattr(media_preview, "render_image", lambda *a: calls.append(a))
    with pytest.raises(NoPreviewError):
        previews.thumb(source_id, path)
    assert calls == []  # remembered as failed


# ---------------------------------------------------------------- GoPro
def test_gopro_tile_comes_from_the_thm(local):
    previews, source_id = local  # no ffmpeg at all: the THM is enough
    _key, data = previews.thumb(source_id, "DCIM/100GOPRO/GX010141.MP4")
    img = image_of(data)
    assert img.size == (160, 120)  # never enlarged
    r, g, b = img.convert("RGB").getpixel((80, 60))
    assert r > 200 and g < 60 and b < 60  # the red THM
    with pytest.raises(FfmpegMissingError):
        previews.thumb(source_id, "DCIM/100GOPRO/GX010142.MP4")  # no THM


def test_gopro_tile_prefers_the_thm_even_with_ffmpeg(media, gallery):
    runner = FakeRunner()
    previews = previews_for(media, FAKE_TOOLS, runner)
    source_id = index_folder(media, gallery)
    previews.thumb(source_id, "DCIM/100GOPRO/GX010141.MP4")
    assert runner.frame_inputs() == []  # no ffmpeg frame: the THM was used
    assert runner.probe_inputs() == [str(gallery / "DCIM" / "100GOPRO" / "GL010141.LRV")]  # duration from the LRV
    previews.thumb(source_id, "DCIM/100GOPRO/GX010142.MP4")
    assert runner.frame_inputs() == [str(gallery / "DCIM" / "100GOPRO" / "GX010142.MP4")]


def test_gopro_stills_come_from_the_lrv(media, gallery):
    runner = FakeRunner(duration=12.0)
    previews = previews_for(media, FAKE_TOOLS, runner)
    source_id = index_folder(media, gallery)
    info = previews.frames(source_id, "DCIM/100GOPRO/GX010141.MP4")
    assert info["available"] is True and info["duration"] == 12.0 and info["needs_transfer"] is False
    lrv = str(gallery / "DCIM" / "100GOPRO" / "GL010141.LRV")
    assert runner.frame_inputs() == [lrv] * 6
    seeks = [float(c[c.index("-ss") + 1]) for c in runner.calls if c[0] == "ffmpeg"]
    assert seeks == [1.0, 3.0, 5.0, 7.0, 9.0, 11.0]
    for i in range(6):
        assert image_of(previews.frame(source_id, "DCIM/100GOPRO/GX010141.MP4", i)[1]).format == "JPEG"
    runner.calls.clear()
    assert previews.frames(source_id, "DCIM/100GOPRO/GX010141.MP4")["available"] is True
    assert runner.calls == []  # cached


def test_stills_without_lrv_come_from_the_video(media, gallery):
    runner = FakeRunner()
    previews = previews_for(media, FAKE_TOOLS, runner)
    source_id = index_folder(media, gallery)
    previews.frames(source_id, "DCIM/Camera/20240101_080000.mp4")
    assert set(runner.frame_inputs()) == {str(gallery / "DCIM" / "Camera" / "20240101_080000.mp4")}


def test_failed_stills_are_reported(media, gallery):
    previews = previews_for(media, FAKE_TOOLS, FakeRunner(returncode=1))
    source_id = index_folder(media, gallery)
    with pytest.raises(NoPreviewError):
        previews.frames(source_id, "DCIM/Camera/20240101_080000.mp4")
    assert not list((media.base / "cache").glob("*.part"))


class PastTheEndRunner(FakeRunner):
    """A video whose last frame starts at ``last`` seconds, like ffmpeg sees it: from just past that on
    there is nothing to write."""

    def __init__(self, duration, last):
        super().__init__(duration=duration)
        self.last = last

    def __call__(self, args, timeout):
        if args[0] == "ffmpeg" and float(args[args.index("-ss") + 1]) > self.last:
            self.calls.append(list(args))
            return subprocess.CompletedProcess(args, 4294967274, b"", b"Nothing was written into output file")
        return super().__call__(args, timeout)


def seeks(runner) -> list[tuple]:
    """(-ss, -t, -frames:v) of every ffmpeg call, None for what is not there."""
    def value(c, option):
        return c[c.index(option) + 1] if option in c else None
    return [(value(c, "-ss"), value(c, "-t"), value(c, "-frames:v")) for c in runner.calls if c[0] == "ffmpeg"]


@pytest.mark.parametrize("duration, last, shown", [
    (0.4, 11 / 30, ("0.000", "0.368", None)),   # 12 frames at 30 fps: the last still, 11/30 s, rounded up to 0.367
    (1.194646, 1.066211, ("0.095", "1.001", None)),  # a phone video whose sound is longer: the last still at 1.095 s
])
def test_a_short_video_gets_its_stills(media, gallery, duration, last, shown):
    runner = PastTheEndRunner(duration, last)
    previews = previews_for(media, FAKE_TOOLS, runner)
    source_id = index_folder(media, gallery)
    info = previews.frames(source_id, "DCIM/Camera/20240101_080000.mp4")
    assert info["available"] is True and info["duration"] == duration
    for i in range(6):
        assert image_of(previews.frame(source_id, "DCIM/Camera/20240101_080000.mp4", i)[1]).format == "JPEG"
    tried = seeks(runner)
    assert [t[1:] for t in tried[:6]] == [(None, "1")] * 6  # each still as before
    assert float(tried[5][0]) > last and tried[6] == shown  # past the last frame: the frame shown then
    assert len(tried) == 7


def test_stills_of_other_videos_are_taken_where_they_were(media, gallery):
    runner = FakeRunner(duration=10.0)
    previews = previews_for(media, FAKE_TOOLS, runner)
    source_id = index_folder(media, gallery)
    assert previews.frames(source_id, "DCIM/Camera/20240101_080000.mp4")["available"] is True
    # rounded as before, not down (4.166 or 9.166 would be another frame of a 30 fps video): the same stills
    assert seeks(runner) == [(ss, None, "1") for ss in ["0.833", "2.500", "4.167", "5.833", "7.500", "9.167"]]


def test_a_broken_video_is_tried_once_more_at_most(media, gallery):
    runner = FakeRunner(duration=12.0, returncode=1)
    previews = previews_for(media, FAKE_TOOLS, runner)
    source_id = index_folder(media, gallery)
    with pytest.raises(NoPreviewError):
        previews.frames(source_id, "DCIM/Camera/20240101_080000.mp4")
    assert seeks(runner) == [("1.000", None, "1"), ("0.000", "1.001", None)]
    assert not list((media.base / "cache").glob("*.part"))


class SlowRunner(FakeRunner):
    """ffmpeg never finishes in time."""

    def __call__(self, args, timeout):
        if args[0] == "ffmpeg":
            self.calls.append(list(args))
            return None
        return super().__call__(args, timeout)


def test_a_still_that_timed_out_is_not_tried_again(media, gallery):
    runner = SlowRunner(duration=0.5)
    previews = previews_for(media, FAKE_TOOLS, runner)
    source_id = index_folder(media, gallery)
    with pytest.raises(NoPreviewError, match="timed out"):
        previews.frames(source_id, "DCIM/Camera/20240101_080000.mp4")
    assert seeks(runner) == [("0.042", None, "1")]


# ---------------------------------------------------------------- ffmpeg missing
def test_without_ffmpeg_videos_have_no_preview_but_images_do(local):
    previews, source_id = local
    status = previews.status()
    assert status["ffmpeg"] is False and status["ffmpeg_version"] is None
    with pytest.raises(FfmpegMissingError):
        previews.thumb(source_id, "DCIM/Camera/20240101_080000.mp4")
    with pytest.raises(FfmpegMissingError):
        previews.frames(source_id, "DCIM/Camera/20240101_080000.mp4")
    item = previews._item(source_id, "DCIM/Camera/20240101_080000.mp4")
    assert previews.cache.failure(item.key("thumb")) is None  # works once ffmpeg is there
    assert previews.thumb(source_id, "DCIM/Camera/20250131_142205.jpg")


def ffmpeg_that_answers(monkeypatch, tmp_path, *answers) -> list[str]:
    """The app finds ffmpeg in a folder of its own. Its ``-version`` gives ``answers`` one after the
    other and the last one from then on (None: it does not run). Returns the programs asked, one per look."""
    folder = fake_exes(tmp_path / "found")
    monkeypatch.setattr(media_preview, "tool_dirs", lambda: [("repo", folder)])
    looks = []

    def version(ffmpeg):
        looks.append(ffmpeg)
        return answers[min(len(looks), len(answers)) - 1]

    monkeypatch.setattr(media_preview, "ffmpeg_version", version)
    return looks


def by_name(runner):
    """``runner`` for tools that were found at a full path: it knows them by their name."""
    return lambda args, timeout: runner([Path(args[0]).stem, *args[1:]], timeout)


def ffmpeg_found(previews, timeout=5.0) -> bool:
    """Asks for the status until it says ffmpeg is there: it is looked for again in the background."""
    deadline = time.monotonic() + timeout
    while not previews.status()["ffmpeg"]:
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def until(condition, timeout=5.0) -> bool:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def test_ffmpeg_that_did_not_run_once_is_looked_for_again_later(media, gallery, tmp_path, monkeypatch):
    """A "ffmpeg -version" that failed or took too long once (a busy drive, a virus scanner) was kept until
    the next start: local sources got no video tiles and stills, and the note "no ffmpeg" stayed."""
    looks = ffmpeg_that_answers(monkeypatch, tmp_path, None, ("9.1", "LGPL"))
    previews = PreviewManager(media, runner=by_name(FakeRunner()), auto=False)
    now = [0.0]
    previews.clock = lambda: now[0]
    source_id = index_folder(media, gallery)
    video = "DCIM/Camera/20240101_080000.mp4"
    assert previews.status()["ffmpeg"] is False
    with pytest.raises(FfmpegMissingError):
        previews.thumb(source_id, video)
    with pytest.raises(FfmpegMissingError):
        previews.frames(source_id, video)
    previews.start(source_id)  # meanwhile a run of all tiles, without those of the videos
    previews.wait()
    assert previews.status()["run"]["state"] == "done"
    item = previews._item(source_id, video)
    assert not {item.key("thumb"), item.key("frames")} & previews.cache.failures()  # nothing kept of that time

    now[0] += 3600
    assert ffmpeg_found(previews), looks
    assert (previews.status()["ffmpeg_version"], len(looks)) == ("9.1", 2)
    assert previews.thumb(source_id, video)
    assert previews.frames(source_id, video)["available"] is True
    now[0] += 24 * 3600
    assert previews.status()["ffmpeg"] is True and len(looks) == 2  # found, it stays found


def test_ffmpeg_is_looked_for_again_now_and_then_one_look_at_a_time_and_nobody_waits(media, tmp_path, monkeypatch):
    looks = ffmpeg_that_answers(monkeypatch, tmp_path, None)
    answer, slow = media_preview.ffmpeg_version, threading.Event()

    def version(ffmpeg):
        result = answer(ffmpeg)
        if len(looks) == 2:
            slow.wait(10)  # a "-version" that takes long
        return result

    monkeypatch.setattr(media_preview, "ffmpeg_version", version)
    previews = PreviewManager(media, auto=False)
    now = [0.0]
    previews.clock = lambda: now[0]
    for _ in range(3):
        assert previews.status()["ffmpeg"] is False
    now[0] += media_preview.TOOLS_AGAIN - 1
    assert previews.status()["ffmpeg"] is False and len(looks) == 1  # not at every request
    now[0] += 1
    assert previews.status()["ffmpeg"] is False
    assert until(lambda: len(looks) == 2)
    for _ in range(3):  # answered while the look goes on, which holds up nothing else either
        assert previews.status()["ffmpeg"] is False and previews._tools_looking
    assert previews._lock.acquire(timeout=5)
    previews._lock.release()
    assert len(looks) == 2  # one look at a time
    slow.set()
    assert until(lambda: not previews._tools_looking)
    now[0] += media_preview.TOOLS_AGAIN - 1  # from the end of the last look
    assert previews.status()["ffmpeg"] is False and len(looks) == 2
    now[0] += 1
    previews.status()
    assert until(lambda: len(looks) == 3)


def test_once_ffmpeg_is_found_the_previews_of_videos_count_as_missing_again(media, gallery, tmp_path, monkeypatch):
    """What could be made was worked out without ffmpeg and kept until the index or the cache changed: the
    page did not offer to make the tiles and stills of the videos."""
    ffmpeg_that_answers(monkeypatch, tmp_path, None, ("9.1", "LGPL"))
    previews = PreviewManager(media, runner=by_name(FakeRunner()), auto=False)
    now = [0.0]
    previews.clock = lambda: now[0]
    source_id = index_folder(media, gallery)
    missing = previews.status(source_id)["missing"]
    assert (missing["tiles"], missing["stills"]) == (3, 0)  # the THM gives a tile without ffmpeg
    now[0] += 3600
    assert ffmpeg_found(previews)
    missing = previews.status(source_id)["missing"]
    assert (missing["tiles"], missing["stills"]) == (5, 3)


def test_without_any_ffmpeg_it_is_not_looked_for_again(media, tmp_path, monkeypatch):
    """As before: only ffmpeg that was there but did not run may work a little later."""
    real, looks = media_preview.find_tools, []

    def find(**kwargs):
        looks.append(kwargs)
        return real([("repo", tmp_path / "nothing")], which=lambda name: None, **kwargs)

    monkeypatch.setattr(media_preview, "find_tools", find)
    previews = PreviewManager(media, auto=False)
    now = [0.0]
    previews.clock = lambda: now[0]
    assert previews.status()["ffmpeg"] is False
    now[0] += 24 * 3600
    assert previews.status()["ffmpeg"] is False
    for thread in threading.enumerate():
        if thread.name == "sizeseeker-ffmpeg":
            thread.join(5)
    assert len(looks) == 1


# ---------------------------------------------------------------- cache
def test_changed_file_needs_a_new_index_and_gets_a_new_key(local, gallery):
    previews, source_id = local
    path = "DCIM/Camera/20250131_142205.jpg"
    old_key, _ = previews.thumb(source_id, path)
    put(gallery / "DCIM" / "Camera" / "20250131_142205.jpg", jpeg_bytes((50, 40), (0, 0, 255)))
    previews.cache.clear()
    with pytest.raises(IndexOutdatedError):
        previews.thumb(source_id, path)
    previews.media.start(source_id)
    previews.media.wait()
    new_key, data = previews.thumb(source_id, path)
    assert new_key != old_key and image_of(data).size == (50, 40)


def test_disconnected_source_answers_from_the_cache_only(local, gallery):
    previews, source_id = local
    _key, data = previews.thumb(source_id, "DCIM/Camera/20250131_142205.jpg")
    os.rename(gallery, gallery.with_name("unplugged"))  # inside tmp_path
    previews._sources = (-1e9, {})
    assert previews.thumb(source_id, "DCIM/Camera/20250131_142205.jpg")[1] == data
    with pytest.raises(NotCachedError):
        previews.thumb(source_id, "DCIM/100GOPRO/GX010141.MP4")


def test_clear_cache_deletes_only_cache_and_tmp(local, gallery, tmp_path):
    previews, source_id = local
    previews.thumb(source_id, "DCIM/Camera/20250131_142205.jpg")
    previews.cache.set_duration("k", 3.0)
    media_tmp = put(previews.cache.tmp / "transfer-leftover.mp4", b"x")
    before_source = snapshot(gallery)
    data = tmp_path / "data"
    keep = [p for p in data.rglob("*") if previews.cache.folder not in p.parents and p != previews.cache.folder
            and previews.cache.tmp not in p.parents and p != previews.cache.tmp]
    assert any(p.name == "index.sqlite" for p in keep) and any(p.name == "sources.json" for p in keep)
    assert previews.cache.size()["files"] >= 3 and media_tmp.exists()
    previews.clear_cache()
    assert not previews.cache.folder.exists() and not previews.cache.tmp.exists()
    assert all(p.exists() for p in keep)
    assert snapshot(gallery) == before_source
    assert previews.cache.size() == {"bytes": 0, "files": 0}


def test_leftover_transfers_are_removed_at_start(media):
    stale = put(media.base / "tmp" / "transfer-0123.mp4", b"x")
    other = put(media.base / "tmp" / "keep.txt", b"x")
    previews_for(media)
    assert not stale.exists() and other.exists()


def test_discard_refuses_files_outside_the_cache(media, tmp_path):
    previews = previews_for(media)
    victim = put(tmp_path / "cam" / "a.jpg", b"x")
    with pytest.raises(ValueError):
        previews.cache.discard(victim)
    assert victim.exists()


# ---------------------------------------------------------------- files opened by other programs
def sharing_violation(path):
    error = PermissionError(13, "used by another process", str(path))
    error.winerror = 32
    return error


class Locked:
    """``os.<name>`` fails ``times`` times for temp files of previews, as if a virus scanner had them open."""

    def __init__(self, monkeypatch, previews, name, times=10**6, before=None):
        self.times, self.calls, self.pauses = times, 0, []
        real = getattr(os, name)

        def locked(path, *args):
            if not str(path).endswith((".part", ".mp4")):
                return real(path, *args)
            self.calls += 1
            if before is not None:
                before(path, *args)
            if self.calls <= self.times:
                raise sharing_violation(path)
            return real(path, *args)

        monkeypatch.setattr(media_preview.os, name, locked)
        previews.cache.sleep = self.pauses.append  # no test waits for real


PHOTO_PATH = "DCIM/Camera/20250131_142205.jpg"


def parts(previews) -> list[str]:
    return [p.name for p in previews.cache.folder.iterdir() if p.name.endswith(".part")]


def test_saving_is_tried_again_while_another_program_has_the_file_open(local, monkeypatch, caplog):
    previews, source_id = local
    locked = Locked(monkeypatch, previews, "replace", times=4)
    key, data = previews.thumb(source_id, PHOTO_PATH)
    assert image_of(data).size == (240, 320) and previews.cache.has(key)
    assert locked.calls == 5 and previews.cache.retries == 4
    assert locked.pauses == sorted(locked.pauses) and 0.8 <= sum(locked.pauses) <= 1.2
    assert parts(previews) == [] and caplog.records == []


@pytest.mark.skipif(sys.platform != "win32", reason="open files can be renamed elsewhere")
def test_saving_survives_a_real_sharing_violation(local, monkeypatch):
    previews, source_id = local
    real, held = media_preview._check_jpeg, []

    def check(path):
        real(path)
        held.append(open(path, "rb"))  # like a virus scanner, until the first pause

    monkeypatch.setattr(media_preview, "_check_jpeg", check)
    previews.cache.sleep = lambda seconds: held[0].close()
    assert previews.thumb(source_id, PHOTO_PATH) and previews.cache.retries == 1 and parts(previews) == []


def test_saving_gives_up_with_an_error_that_is_not_remembered(local, monkeypatch, caplog):
    previews, source_id = local
    locked = Locked(monkeypatch, previews, "replace")
    with pytest.raises(CacheLockedError) as caught:
        previews.thumb(source_id, PHOTO_PATH)
    assert caught.value.reason == "cache_locked" and locked.calls == 5
    key = previews._item(source_id, PHOTO_PATH).key("thumb")
    assert previews.cache.failure(key) is None and not previews.cache.has(key) and parts(previews) == []
    [record] = caplog.records
    assert record.exc_info is None
    assert PHOTO_PATH in record.getMessage() and "cache_locked (WinError 32)" in record.getMessage()
    with pytest.raises(CacheLockedError):
        previews.view(source_id, PHOTO_PATH)
    locked.times = 0
    assert previews.thumb(source_id, PHOTO_PATH)  # works again as soon as the other program is done


def test_a_preview_another_request_saved_first_is_a_success(local, monkeypatch):
    previews, source_id = local
    other = jpeg_bytes((9, 9))
    locked = Locked(monkeypatch, previews, "replace", before=lambda part, target: put(Path(target), other))
    assert previews.thumb(source_id, PHOTO_PATH)[1] == other
    assert locked.calls == 1 and locked.pauses == [] and parts(previews) == []


def test_a_locked_output_is_no_broken_output(local, monkeypatch):
    previews, source_id = local
    previews.cache.sleep = lambda seconds: None
    real, calls = media_preview._check_jpeg, []

    def check(path):
        calls.append(path)
        if len(calls) < 3:
            with monkeypatch.context() as m:
                m.setattr(media_preview.Image, "open", lambda p: (_ for _ in ()).throw(sharing_violation(p)))
                real(path)
        real(path)

    monkeypatch.setattr(media_preview, "_check_jpeg", check)
    assert previews.thumb(source_id, PHOTO_PATH) and len(calls) == 3


def test_temp_files_in_use_are_removed_later(local, monkeypatch, caplog):
    previews, source_id = local
    Locked(monkeypatch, previews, "replace")
    with pytest.raises(CacheLockedError):
        with monkeypatch.context() as m:
            locked = Locked(m, previews, "remove")
            previews.thumb(source_id, PHOTO_PATH)
    assert locked.calls == 5
    [left] = parts(previews)
    assert [r.exc_info for r in caplog.records] == [None, None] and left in caplog.text
    keep = put(previews.cache.folder / "notes.part", b"x")  # not one of ours
    previews_for(previews.media)  # the next start
    assert parts(previews) == ["notes.part"] and keep.exists()


def test_a_run_goes_on_after_locked_files_and_reports_the_retries(media, tmp_path, monkeypatch, caplog):
    for i in range(3):
        put(tmp_path / "pics" / f"a{i}.jpg", jpeg_bytes())
    previews = previews_for(media)
    source_id = index_folder(media, tmp_path / "pics")
    locked = Locked(monkeypatch, previews, "replace", times=7)  # a0: 5 tries in vain, a1: 2 more
    with caplog.at_level(logging.INFO):
        previews.start(source_id)
        previews.wait()
    run = previews.status()["run"]
    assert (run["state"], run["done"], run["made"], run["errors"]) == ("done", 3, 2, 1)
    assert locked.calls == 5 + 3 + 1 and all(r.exc_info is None for r in caplog.records)
    summary = [r.getMessage() for r in caplog.records if r.getMessage().startswith("previews of")]
    assert summary == [f"previews of pics ({source_id}): done, 3 of 3 files, 2 made, 1 errors, 0 without preview,"
                       " 6 retries of locked files"]


# ---------------------------------------------------------------- background tiles
def test_tiles_are_made_after_indexing(media, gallery):
    previews = previews_for(media, auto=True)
    source_id = index_folder(media, gallery)
    wait_for_run(previews)
    run = previews.status()["run"]
    assert run["source"] == source_id and run["state"] == "done"
    assert (run["done"], run["total"], run["made"], run["errors"]) == (5, 5, 2, 3)  # jpg + THM; heic, 2x no ffmpeg
    folder = media.folder(source_id, "DCIM/Camera")
    previews.annotate(source_id, folder["files"], folder["path"])
    assert {f["name"]: f["thumb"] for f in folder["files"]} == {
        "20240101_080000.mp4": False, "20250131_142205.jpg": True, "20250131_142206.heic": False}
    previews.start(source_id)  # manual: everything is cached or known to fail
    previews.wait()
    assert previews.status()["run"]["made"] == 0 and previews.status()["run"]["done"] == 5


def test_no_tiles_without_auto(media, gallery):
    previews = previews_for(media, auto=False)
    index_folder(media, gallery)
    assert previews.status()["run"] is None


def test_background_run_is_cancellable_and_exclusive(media, gallery):
    gate = threading.Event()
    runner = FakeRunner(gate=gate)
    previews = previews_for(media, FAKE_TOOLS, runner)
    source_id = index_folder(media, gallery)
    previews.start(source_id)
    try:
        assert runner.started.wait(5)
        assert previews.status()["run"]["state"] == "running"
        with pytest.raises(PreviewsBusyError):
            previews.start(source_id)
        with pytest.raises(PreviewsBusyError):
            previews.clear_cache()
        previews._indexed(source_id)  # hook while busy: queued, not started twice
        assert previews.pending == []  # auto is off for this manager
        previews.auto = True
        previews._indexed(source_id)
        assert previews.pending == [source_id]
        assert previews.cancel() is True
    finally:
        gate.set()
        previews.wait()
    run = previews.status()["run"]
    assert run["state"] == "cancelled" and run["done"] < run["total"] and previews.pending == []


def test_durations_are_stored_for_the_gallery(media, gallery):
    previews = previews_for(media, FAKE_TOOLS, FakeRunner(duration=42.5))
    source_id = index_folder(media, gallery)
    previews.thumb(source_id, "DCIM/Camera/20240101_080000.mp4")
    folder = media.folder(source_id, "DCIM/Camera")
    previews.annotate(source_id, folder["files"], folder["path"])
    durations = {f["name"]: f["duration"] for f in folder["files"]}
    assert durations == {"20240101_080000.mp4": 42.5, "20250131_142205.jpg": None, "20250131_142206.heic": None}


# ---------------------------------------------------------------- MTP
VIDEO = bytes(range(256)) * 40          # 10240 bytes
LRV = b"L" * 3000
THM = jpeg_bytes((160, 120), (255, 0, 0))
PHOTO = jpeg_bytes((800, 600), (0, 255, 0))
DEVICE_THUMB = jpeg_bytes((160, 120), (0, 0, 255))


class FakeDevice:
    """A session with a FakePhone. It ends when the phone is plugged in again."""

    last_failures = 0

    def __init__(self, phone):
        self.phone, self.plugged = phone, phone.plugged

    def object(self, object_id):
        if self.plugged != self.phone.plugged:
            raise OSError("session of an unplugged device")
        return self.phone.object(object_id)

    def thumbnail(self, object_id):
        self.phone.calls.append(("thumbnail", self.object(object_id)))
        return self.phone.thumbs.get(self.object(object_id))

    def read(self, object_id, chunk=1024, limit=None):
        self.phone.calls.append(("read", self.object(object_id)))
        data = self.phone.contents[self.object(object_id)]
        for start in range(0, len(data), self.phone.chunk):
            if self.phone.read_gate is not None:
                self.phone.reading.set()
                self.phone.read_gate.wait(10)
            if self.phone.fail_at is not None and start >= self.phone.fail_at:
                raise OSError("unplugged")
            yield data[start:start + self.phone.chunk]

    def object_info(self, object_id):
        return replace(self.phone.tree[self.object(object_id)][0], id=object_id)

    def children(self, object_id):
        self.phone.listed.append(self.object(object_id))
        self.last_failures, found = 0, []
        for child in self.phone.tree[self.object(object_id)][1]:
            try:
                found.append(self.object_info(self.phone.number(child)))
            except Exception:  # noqa: BLE001 - like wpd.Device
                self.last_failures += 1
        return found

    def duration(self, object_id):
        return self.phone.durations.get(self.object(object_id))


class FakePhone(FakeMtpSource):
    """A phone with the files of ``listings``. Their object ids only name the objects in the
    tests (``calls``, ``listed``, ``contents``, ...): the ids the app gets to see are the same
    at first, but :meth:`replug` gives every one of them to another file or folder."""

    def __init__(self, listings):
        super().__init__(listings)
        self.plugged, self.numbers, self.listed = 0, {}, []  # listed: the folders, once per listing
        self.original_names = {}  # objects whose name on the phone is not the one in the index
        self._tree, self._tree_of, self._objects = None, None, (None, None, {})
        self.reading = threading.Event()
        self.contents = {"o1": PHOTO, "o3": VIDEO, "g1": VIDEO, "g2": THM, "g3": LRV}
        self.thumbs = {"o1": DEVICE_THUMB, "o3": DEVICE_THUMB, "g1": DEVICE_THUMB}
        self.durations = {"o3": 61.0}
        self.calls, self.chunk, self.read_gate, self.fail_at = [], 1024, None, None

    @property
    def tree(self) -> dict:
        """object -> (wpd.ObjectInfo, [its children]), made from the listings whenever these are replaced."""
        if self._tree_of is not self.listings:
            self._tree_of = self.listings
            self._tree = tree = {wpd.ROOT: (wpd.ObjectInfo("", "", None, None, True), [])}
            folders = {"": wpd.ROOT}
            for listing in self.listings:
                path = ""
                for part in listing.path.split("/") if listing.path else ():
                    parent, path = path, f"{path}/{part}" if path else part
                    last = path == listing.path
                    if path in folders and not (last and listing.object_id not in (None, folders[path])):
                        continue
                    folder = (listing.object_id if last else None) or f"folder {path}"
                    folders.setdefault(path, folder)
                    tree[folder] = (wpd.ObjectInfo("", part, None, None, True), [])
                    tree[folders[parent]][1].append(folder)
                target = listing.object_id if listing.object_id in tree else folders[listing.path]
                for f in listing.files:
                    name = self.original_names.get(f.object_id, f.name)
                    tree[f.object_id] = (wpd.ObjectInfo("", name, f.size, f.mtime, False), [])
                    tree[target][1].append(f.object_id)
        return self._tree

    def number(self, name):
        return self.numbers.get(name, name)

    def object(self, object_id):
        if self._objects[0] is not self.tree or self._objects[1] is not self.numbers:
            self._objects = self.tree, self.numbers, {self.number(name): name for name in self.tree}
        if object_id not in self._objects[2]:
            raise OSError("no such object")
        return self._objects[2][object_id]

    def replug(self, shift=1):
        """Unplugged and plugged in: new ids, every old one now belongs to something else."""
        self.plugged += 1
        names = [name for name in self.tree if name != wpd.ROOT]
        old = [self.number(name) for name in names]
        self.numbers = dict(zip(names, old[shift:] + old[:shift]))
        assert all(self.number(name) != before for name, before in zip(names, old))

    def walk(self, cancel=None, progress=None, want=None):
        for listing in super().walk(cancel, progress, want):
            yield FolderListing(listing.path, self.number(listing.object_id), [
                FileItem(f.name, f.size, f.mtime, self.number(f.object_id)) for f in listing.files], listing.error)

    @contextmanager
    def _opened(self):
        yield FakeDevice(self)

    def open(self):
        return self._opened()


def phone_listings():
    return [
        FolderListing("", None, []),
        FolderListing("Phone/DCIM/Camera", "c", [
            FileItem("20250131_142205.jpg", len(PHOTO), MTIME, "o1"),
            FileItem("20240101_080000.mp4", len(VIDEO), MTIME, "o3"),
        ]),
        FolderListing("Phone/DCIM/GoPro", "g", [
            FileItem("GX010007.MP4", len(VIDEO), MTIME, "g1"),
            FileItem("GX010007.THM", len(THM), MTIME, "g2"),
            FileItem("GL010007.LRV", len(LRV), MTIME, "g3"),
        ]),
    ]


@pytest.fixture
def phone_setup(tmp_path):
    phone = FakePhone(phone_listings())
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
    runner = FakeRunner(duration=30.0)
    previews = previews_for(media, FAKE_TOOLS, runner)
    media.start(phone.id)
    media.wait()
    assert media.status()["build"]["state"] == "done"
    yield SimpleNamespace(phone=phone, media=media, previews=previews, runner=runner)
    if phone.read_gate is not None:
        phone.read_gate.set()
    previews.cancel_frames_job()
    previews.wait()


def transfer_files(media):
    folder = media.base / "tmp"
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def test_mtp_tiles_use_the_device_thumbnail_never_the_file(phone_setup):
    s = phone_setup
    for path in ("Phone/DCIM/Camera/20250131_142205.jpg", "Phone/DCIM/Camera/20240101_080000.mp4"):
        _key, data = s.previews.thumb(s.phone.id, path)
        assert image_of(data).getpixel((80, 60))[2] > 200  # the blue device thumbnail
    assert ("read", "o1") not in s.phone.calls and ("read", "o3") not in s.phone.calls
    assert s.runner.calls == []
    item = s.previews._item(s.phone.id, "Phone/DCIM/Camera/20240101_080000.mp4")
    assert s.previews.cache.durations([item.key("media")]) == {item.key("media"): 61.0}


def test_mtp_gopro_tile_reads_only_the_thm(phone_setup):
    s = phone_setup
    _key, data = s.previews.thumb(s.phone.id, "Phone/DCIM/GoPro/GX010007.MP4")
    assert image_of(data).getpixel((80, 60))[0] > 200  # red THM, not the blue device thumbnail
    assert [c for c in s.phone.calls if c[0] == "read"] == [("read", "g2")]


def test_mtp_tile_without_device_thumbnail(phone_setup):
    s = phone_setup
    s.phone.thumbs.clear()
    with pytest.raises(NoPreviewError):
        s.previews.thumb(s.phone.id, "Phone/DCIM/Camera/20250131_142205.jpg")
    assert ("read", "o1") not in s.phone.calls


def test_mtp_background_tiles(phone_setup):
    s = phone_setup
    s.previews.start(s.phone.id)
    s.previews.wait()
    run = s.previews.status()["run"]
    assert (run["state"], run["done"], run["made"], run["errors"]) == ("done", 3, 3, 0)
    assert [c for c in s.phone.calls if c[0] == "read"] == [("read", "g2")]


class FlakyPhone(FakePhone):
    """60 photos. Reading the thumbnail of ``broken`` ones raises like a COMError
    E_FAIL. ``unplug_at``: the phone is gone from that photo on. ``replug_at``:
    unplugged and plugged in again there, only sessions opened later still work.
    ``dead``: no thumbnails at all, but everything else answers. ``dead_at``: from
    that photo on."""

    def __init__(self, broken=(), unplug_at=None, replug_at=None, dead_at=None):
        files = [FileItem(f"p{i:02}.jpg", len(PHOTO), MTIME + i, f"p{i:02}") for i in range(60)]
        super().__init__([FolderListing("", None, []), FolderListing("DCIM", "d", files)])
        self.contents = {f.object_id: PHOTO for f in files}
        self.broken = {f"p{i:02}" for i in broken}
        self.unplug_at, self.replug_at, self.dead_at = unplug_at, replug_at, dead_at
        self.unplugged, self.dead, self.hidden = False, False, False

    @contextmanager
    def _opened(self):
        if self.unplugged:
            raise OSError("ERROR_DEVICE_NOT_CONNECTED")
        yield FlakyDevice(self)
        if self.unplugged:
            raise OSError("closing an unplugged device fails too")


def shade(i: int) -> tuple[int, int, int]:
    """The colour of the device thumbnail of photo ``i``."""
    return 4 * i, 255 - 4 * i, 128


SHADES = {f"p{i:02}": jpeg_bytes((16, 12), shade(i)) for i in range(60)}


class FlakyDevice(FakeDevice):
    def thumbnail(self, object_id):
        phone = self.phone
        name = self.object(object_id)
        phone.calls.append(("thumbnail", name))
        number = int(name[1:])
        if number == phone.unplug_at:
            phone.unplugged = True
        if number == phone.dead_at:
            phone.dead, phone.dead_at = True, None
        if number == phone.replug_at:
            phone.replug_at = None
            phone.replug()
            raise RuntimeError("COMError 0x8007001F")
        if phone.unplugged or phone.dead or name in phone.broken:
            raise RuntimeError("COMError 0x80004005")
        return SHADES[name]

    def object_info(self, object_id):
        if self.phone.hidden:
            raise RuntimeError("COMError 0x80042009")
        return super().object_info(object_id)


def run_tiles(tmp_path, phone):
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
    previews = previews_for(media)
    media.start(phone.id)
    media.wait()
    previews.start(phone.id)
    previews.wait()
    return previews, previews.status()["run"]


def test_files_without_device_thumbnail_never_end_the_run_and_are_remembered(tmp_path):
    phone = FlakyPhone(broken=range(5, 55))  # 50 in a row
    previews, run = run_tiles(tmp_path, phone)
    assert (run["state"], run["error"]) == ("done", None)
    assert (run["done"], run["total"], run["made"], run["errors"]) == (60, 60, 10, 50)

    phone.calls.clear()
    previews.start(phone.id)  # the next run does not ask the phone again
    previews.wait()
    again = previews.status()["run"]
    assert (again["state"], again["done"], again["made"], again["errors"]) == ("done", 60, 0, 0)
    assert run["no_preview"] == again["no_preview"] == 50
    with pytest.raises(NoPreviewError):  # placeholder at once
        previews.thumb(phone.id, "DCIM/p05.jpg")
    assert phone.calls == []


def test_phone_unplugged_during_the_run(tmp_path):
    phone = FlakyPhone(broken=[3], unplug_at=30)
    previews, run = run_tiles(tmp_path, phone)
    assert run["state"] == "error" and run["error"] == "source_disconnected"
    assert (run["done"], run["made"], run["errors"]) == (30, 29, 1)
    assert previews.cache.failure(previews._item(phone.id, "DCIM/p03.jpg").key("thumb")) is not None
    assert previews.cache.failure(previews._item(phone.id, "DCIM/p30.jpg").key("thumb")) is None

    previews.start(phone.id)  # still unplugged: opening fails
    previews.wait()
    run = previews.status()["run"]
    assert run["state"] == "error" and run["error"] == "source_disconnected" and run["done"] == 0

    phone.unplugged, phone.unplug_at = False, None  # plugged in again: goes on where it stopped
    previews.start(phone.id)
    previews.wait()
    run = previews.status()["run"]
    assert (run["state"], run["done"], run["made"], run["errors"]) == ("done", 60, 30, 0)


def test_unreadable_phone_objects_are_errors_but_not_remembered(tmp_path):
    phone = FlakyPhone()
    phone.hidden = True  # e.g. the storage is locked: says nothing about the files
    previews, run = run_tiles(tmp_path, phone)
    assert (run["state"], run["error"], run["done"], run["errors"]) == ("error", "device_error", 20, 20)
    phone.hidden = False
    previews.start(phone.id)
    previews.wait()
    assert previews.status()["run"]["made"] == 60


def test_local_folder_vanishes_during_the_run(media, gallery):
    gate = threading.Event()
    runner = FakeRunner(gate=gate, returncode=1)
    previews = previews_for(media, FAKE_TOOLS, runner)
    source_id = index_folder(media, gallery)
    previews.start(source_id)
    try:
        assert runner.started.wait(5)  # at GX010142.MP4
        os.rename(gallery, gallery.with_name("unplugged"))  # inside tmp_path
    finally:
        gate.set()
        previews.wait()
    run = previews.status()["run"]
    assert run["state"] == "error" and run["error"] == "source_disconnected"
    assert (run["done"], run["made"], run["errors"]) == (1, 1, 0)
    assert previews.cache.failure(previews._item(source_id, "DCIM/100GOPRO/GX010142.MP4").key("thumb")) is None


def test_broken_local_files_never_end_the_run(media, tmp_path):
    for i in range(50):
        put(tmp_path / "pics" / f"a{i:02}.jpg", b"no image")
    put(tmp_path / "pics" / "z.jpg", PHOTO)
    previews = previews_for(media)
    previews.start(index_folder(media, tmp_path / "pics"))
    previews.wait()
    run = previews.status()["run"]
    assert (run["state"], run["done"], run["made"], run["errors"]) == ("done", 51, 1, 50)


def test_mtp_view_transfers_the_image(phone_setup):
    s = phone_setup
    _key, data = s.previews.view(s.phone.id, "Phone/DCIM/Camera/20250131_142205.jpg")
    assert image_of(data).size == (800, 600) and ("read", "o1") in s.phone.calls
    assert transfer_files(s.media) == []


def test_mtp_stills_need_a_transfer(phone_setup):
    s = phone_setup
    info = s.previews.frames(s.phone.id, "Phone/DCIM/Camera/20240101_080000.mp4")
    assert info["available"] is False and info["needs_transfer"] is True
    assert info["size"] == len(VIDEO) and info["estimated_seconds"] == round(len(VIDEO) / MTP_BYTES_PER_SECOND, 1)
    gopro = s.previews.frames(s.phone.id, "Phone/DCIM/GoPro/GX010007.MP4")
    assert gopro["needs_transfer"] is True and gopro["size"] == len(LRV)  # the LRV is transferred
    assert not [c for c in s.phone.calls if c[0] == "read"] and s.runner.calls == []
    with pytest.raises(NotCachedError):
        s.previews.frame(s.phone.id, "Phone/DCIM/Camera/20240101_080000.mp4", 0)


def test_mtp_frames_job_transfers_into_tmp_and_deletes_the_file(phone_setup):
    s = phone_setup
    s.phone.read_gate = threading.Event()
    job = s.previews.start_frames_job(s.phone.id, "Phone/DCIM/GoPro/GX010007.MP4")
    assert s.phone.reading.wait(5)
    [name] = transfer_files(s.media)
    assert name.startswith("transfer-") and name.endswith(".mp4")
    assert job.status()["state"] == "transferring" and job.status()["total"] == len(LRV)
    s.phone.read_gate.set()
    s.previews.wait()
    assert job.status()["state"] == "done" and job.status()["bytes"] == len(LRV)
    assert ("read", "g3") in s.phone.calls and ("read", "g1") not in s.phone.calls
    assert {Path(p).parent for p in s.runner.frame_inputs()} == {s.media.base / "tmp"}
    assert transfer_files(s.media) == []
    info = s.previews.frames(s.phone.id, "Phone/DCIM/GoPro/GX010007.MP4")
    assert info["available"] is True and info["duration"] == 30.0


def test_mtp_frames_job_cancel_deletes_the_transfer(phone_setup):
    s = phone_setup
    s.phone.read_gate = threading.Event()
    job = s.previews.start_frames_job(s.phone.id, "Phone/DCIM/Camera/20240101_080000.mp4")
    assert s.phone.reading.wait(5) and len(transfer_files(s.media)) == 1
    with pytest.raises(media_preview.FramesJobBusyError):
        s.previews.start_frames_job(s.phone.id, "Phone/DCIM/Camera/20240101_080000.mp4")
    assert s.previews.cancel_frames_job() is True
    s.phone.read_gate.set()
    s.previews.wait()
    assert job.status()["state"] == "cancelled" and transfer_files(s.media) == []
    assert s.runner.frame_inputs() == []


def test_mtp_frames_job_error_deletes_the_transfer(phone_setup):
    s = phone_setup
    s.phone.fail_at = 4096
    job = s.previews.start_frames_job(s.phone.id, "Phone/DCIM/Camera/20240101_080000.mp4")
    s.previews.wait()
    assert job.status()["state"] == "error" and 0 < job.status()["bytes"] < len(VIDEO)
    assert transfer_files(s.media) == []


def test_mtp_frames_job_render_error_keeps_the_video_for_playing(phone_setup):
    s = phone_setup
    s.runner.returncode = 1
    job = s.previews.start_frames_job(s.phone.id, "Phone/DCIM/Camera/20240101_080000.mp4")
    s.previews.wait()
    assert job.status()["state"] == "error" and job.status()["bytes"] == len(VIDEO)
    [name] = transfer_files(s.media)
    assert name.startswith("play-") and {Path(p).name for p in s.runner.frame_inputs()} == {name}


def test_mtp_frames_job_with_a_locked_cache_file(phone_setup, monkeypatch, caplog):
    s = phone_setup
    Locked(monkeypatch, s.previews, "replace")
    job = s.previews.start_frames_job(s.phone.id, "Phone/DCIM/Camera/20240101_080000.mp4")
    s.previews.wait()
    assert (job.status()["state"], job.status()["error"]) == ("error", "cache_locked")
    assert transfer_files(s.media) == [] and [r.exc_info for r in caplog.records] == [None]


def test_mtp_frames_job_checks_free_space_first(phone_setup, monkeypatch):
    s = phone_setup
    monkeypatch.setattr(media_preview.shutil, "disk_usage", lambda path: SimpleNamespace(free=1000))
    with pytest.raises(InsufficientSpaceError):
        s.previews.start_frames_job(s.phone.id, "Phone/DCIM/Camera/20240101_080000.mp4")
    assert not [c for c in s.phone.calls if c[0] == "read"] and transfer_files(s.media) == []


def test_mtp_stills_without_ffmpeg_transfer_nothing(phone_setup):
    s = phone_setup
    s.previews._tools = Tools()
    with pytest.raises(FfmpegMissingError):
        s.previews.frames(s.phone.id, "Phone/DCIM/Camera/20240101_080000.mp4")
    with pytest.raises(FfmpegMissingError):
        s.previews.start_frames_job(s.phone.id, "Phone/DCIM/Camera/20240101_080000.mp4")
    assert s.previews.job is None and not [c for c in s.phone.calls if c[0] == "read"]
    assert transfer_files(s.media) == []


def test_frames_job_is_only_for_phone_videos(phone_setup):
    s = phone_setup
    with pytest.raises(WrongKindError):
        s.previews.start_frames_job(s.phone.id, "Phone/DCIM/Camera/20250131_142205.jpg")


def test_local_videos_need_no_frames_job(local):
    previews, source_id = local
    with pytest.raises(WrongKindError):
        previews.start_frames_job(source_id, "DCIM/Camera/20240101_080000.mp4")


# ---------------------------------------------------------------- wpd lock
def test_device_list_does_not_wait_for_a_transfer(monkeypatch):
    monkeypatch.setattr(wpd, "_api", lambda: object())
    monkeypatch.setattr(wpd, "LIST_WAIT", 0.05)
    monkeypatch.setattr(wpd, "_last_devices", [])
    monkeypatch.setattr(wpd, "_list_devices", lambda: ["phone"])
    assert wpd.list_devices() == ["phone"]
    monkeypatch.setattr(wpd, "_list_devices", lambda: pytest.fail("must not open devices while busy"))
    held, done = threading.Event(), threading.Event()

    def transfer():
        with wpd.LOCK:
            held.set()
            done.wait(5)

    worker = threading.Thread(target=transfer)
    worker.start()
    try:
        assert held.wait(5)
        assert wpd.list_devices() == ["phone"]  # the last known list
    finally:
        done.set()
        worker.join()


# ---------------------------------------------------------------- real ffmpeg
@needs_ffmpeg
def test_real_ffmpeg_tile_and_stills(media, tmp_path):
    clip = tmp_path / "clips" / "clip.mp4"
    clip.parent.mkdir()
    made = subprocess.run(
        [REAL_TOOLS.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "testsrc=duration=3:size=640x360:rate=10", "-c:v", "mpeg4", "-y", str(clip)],
        capture_output=True, timeout=60, creationflags=media_preview.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert made.returncode == 0, made.stderr
    before = clip.read_bytes()
    previews = previews_for(media, REAL_TOOLS)
    source_id = index_folder(media, clip.parent)
    _key, tile = previews.thumb(source_id, "clip.mp4")
    assert image_of(tile).format == "JPEG" and image_of(tile).size == (320, 180)
    info = previews.frames(source_id, "clip.mp4")
    assert info["available"] is True and info["duration"] == pytest.approx(3.0, abs=0.2)
    for i in range(6):
        assert image_of(previews.frame(source_id, "clip.mp4", i)[1]).size == (640, 360)
    assert clip.read_bytes() == before and sorted(os.listdir(clip.parent)) == ["clip.mp4"]
    assert not list((media.base / "cache").glob("*.part"))


@needs_ffmpeg
@pytest.mark.parametrize("sound, distinct", [
    (None, 6),  # 12 frames: the last one starts at 0.36667 s, the last still at 0.367 s
    (0.6, 4),   # sound 0.2 s longer: the stills at 0.45 and 0.55 s lie past the picture
])
def test_real_ffmpeg_stills_of_a_very_short_video(media, tmp_path, sound, distinct):
    clip = tmp_path / "clips" / "short.mp4"  # a picture of 0.4 s
    clip.parent.mkdir()
    audio = [] if sound is None else ["-f", "lavfi", "-i", f"sine=frequency=440:duration={sound}", "-c:a", "aac"]
    made = subprocess.run(
        [REAL_TOOLS.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "testsrc=duration=0.4:size=640x360:rate=30", *audio, "-c:v", "mpeg4", "-y", str(clip)],
        capture_output=True, timeout=60, creationflags=media_preview.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert made.returncode == 0, made.stderr
    before = clip.read_bytes()
    previews = previews_for(media, REAL_TOOLS)
    source_id = index_folder(media, clip.parent)
    info = previews.frames(source_id, "short.mp4")
    assert info["available"] is True and info["duration"] == pytest.approx(sound or 0.4, abs=0.01)
    stills = [previews.frame(source_id, "short.mp4", i)[1] for i in range(6)]
    assert all(image_of(still).size == (640, 360) for still in stills)
    assert len(set(stills)) == distinct  # different frames, the last one too
    if sound:  # still 3 (0.35 s) is the last frame already: the two after it are that frame as well
        assert stills[3] == stills[4] == stills[5]
    assert clip.read_bytes() == before and sorted(os.listdir(clip.parent)) == ["short.mp4"]
    assert not list((media.base / "cache").glob("*.part"))
