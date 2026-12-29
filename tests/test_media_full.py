"""``GET /api/media/full``: pictures for zooming in. Originals of local sources are sent as they are,
everything else is made into a JPEG that stays for a while. Only with fake phones."""

import io
import os
import sys
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from sizeseekerweb import media_preview, wpd
from sizeseekerweb.app import create_app
from sizeseekerweb.media_preview import (
    BROWSER_IMAGES,
    FULL_BYTES,
    FULL_FILE,
    FULL_KEPT,
    FULL_SIZE,
    SPACE_RESERVE,
    VIEW_SIZE,
    render_image,
)
from sizeseekerweb.media_sources import LocalSource

from .conftest import BASE_URL, PORT, write
from .test_media_api import TRAVERSAL, add_and_index
from .test_media_phone import CAMERA
from .test_media_play import VIDEOS, Player, VideoPhone
from .test_media_preview import image_of, jpeg_bytes, put, snapshot, transfer_files
from .test_network_paths import NETWORK_PATHS, disk, indexed, move_to_network  # noqa: F401

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows paths")
PICTURES = [f"{CAMERA}/p{i:02}.jpg" for i in range(FULL_KEPT + 2)]
LARGE, SCAN = f"{CAMERA}/large.jpg", f"{CAMERA}/scan.png"


def profile(space=b"RGB ") -> bytes:
    """Looks like an ICC profile to everybody who only passes it on."""
    return bytes(16) + space + bytes(108)


def picture(form: str, size=(40, 30), mode="RGB", color=None, **options) -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, color or (255, 0, 0)).save(out, form, **options)
    return out.getvalue()


def large_photo() -> bytes:
    """Wider than FULL_SIZE, lying on its side, red on the left (which is the top), blue on the right."""
    img = Image.new("RGB", (FULL_SIZE + 808, 90), (0, 0, 255))
    img.paste((255, 0, 0), (0, 0, 4500, 90))
    exif = Image.Exif()
    exif[0x0112] = 6  # has to be turned by 90 degrees
    out = io.BytesIO()
    img.save(out, "JPEG", exif=exif, icc_profile=profile())
    return out.getvalue()


def get(client, source, path, name="full", **headers):
    return client.get(f"/api/media/{name}", params={"source": source, "path": path}, headers=headers)


def code(response):
    return response.status_code, response.json()["detail"]["code"]


def same(client, source, path, response) -> bool:
    """The page asks a second time, with what it knows: a 304 without content."""
    again = get(client, source, path, **{"If-None-Match": response.headers["etag"]})
    return (again.status_code, again.content, again.headers["etag"]) == (304, b"", response.headers["etag"])


# ---------------------------------------------------------------- colour profiles
def profile_after(data: bytes, **options):
    out = io.BytesIO()
    render_image(io.BytesIO(data), 100, out, **options)
    img = image_of(out.getvalue())
    assert (img.format, img.mode) == ("JPEG", "RGB")
    return img.info.get("icc_profile")


def test_the_colour_profile_stays_if_it_still_fits():
    photo = picture("JPEG", icc_profile=profile())
    assert profile_after(photo) is None  # as ever for tiles and the large view
    assert profile_after(photo, keep_profile=True) == profile()
    assert profile_after(picture("JPEG"), keep_profile=True) is None
    see_through = picture("PNG", mode="RGBA", color=(255, 0, 0, 9), icc_profile=profile())
    assert profile_after(see_through, keep_profile=True) == profile()
    cmyk = picture("JPEG", mode="CMYK", color=(0, 9, 9, 0), icc_profile=profile(b"CMYK"))
    assert image_of(cmyk).info["icc_profile"] == profile(b"CMYK")
    assert profile_after(cmyk, keep_profile=True) is None
    grey = picture("JPEG", mode="L", color=9, icc_profile=profile(b"GRAY"))
    assert profile_after(grey, keep_profile=True) is None
    assert profile_after(picture("JPEG", icc_profile=b"short"), keep_profile=True) is None


# ---------------------------------------------------------------- local pictures
ORIGINALS = {
    "a.jpg": ("image/jpeg", jpeg_bytes((400, 300), orientation=6)), "b.JPEG": ("image/jpeg", picture("JPEG")),
    "c.png": ("image/png", picture("PNG")), "d.webp": ("image/webp", picture("WEBP")),
    "e.gif": ("image/gif", picture("GIF")),
}


@pytest.fixture
def album(client, tmp_path):
    folder = tmp_path / "album"
    for name, (_type, data) in ORIGINALS.items():
        put(folder / name, data)
    put(folder / "raw.dng", picture("TIFF", (FULL_SIZE + 8, 20), icc_profile=profile()))
    put(folder / "phone.heic", b"ftypheic" * 20)
    put(folder / "clip.mp4", b"v" * 99)
    client.app.state.media.previews.auto = False
    s = SimpleNamespace(client=client, folder=folder, source=add_and_index(client, folder),
                        media=client.app.state.media, data=tmp_path / "data")
    s.get = lambda path, **headers: get(client, s.source, path, **headers)
    return s


def test_local_originals_are_sent_as_they_are(album, monkeypatch):
    monkeypatch.setattr("mimetypes.guess_type", lambda *a, **k: pytest.fail("may be anything on this computer"))
    monkeypatch.setattr(media_preview, "render_image", lambda *a, **k: pytest.fail("nothing to make"))
    assert {os.path.splitext(name)[1].lower() for name in ORIGINALS} == BROWSER_IMAGES.keys()
    before, data = snapshot(album.folder), snapshot(album.data)
    for name, (media_type, content) in ORIGINALS.items():
        r = album.get(name)
        assert (r.status_code, r.headers["content-type"], r.content) == (200, media_type, content), name
        key = album.media.previews._item(album.source, name).key("full")
        assert (r.headers["etag"], r.headers["cache-control"]) == (f'"{key}"', "private, no-cache")
        assert "content-disposition" not in r.headers and same(album.client, album.source, name, r)
        assert get(album.client, album.source, name, **{"If-None-Match": '"old"'}).content == content
    assert snapshot(album.folder) == before and snapshot(album.data) == data  # nothing new, nowhere


def test_other_local_formats_are_made_into_a_jpeg_once(album, monkeypatch):
    before, made = snapshot(album.folder), []
    monkeypatch.setattr(media_preview, "render_image", lambda *a, **k: made.append(a) or render_image(*a, **k))
    r = album.get("raw.dng")
    img = image_of(r.content)
    assert (r.status_code, r.headers["content-type"], img.format) == (200, "image/jpeg", "JPEG")
    assert max(img.size) == FULL_SIZE and img.info["icc_profile"] == profile()
    [name] = transfer_files(album.media)
    assert FULL_FILE.fullmatch(name) and r.headers["etag"] == f'"{name[5:45]}"'
    assert (album.media.base / "tmp" / name).read_bytes() == r.content
    assert same(album.client, album.source, "raw.dng", r) and album.get("raw.dng").content == r.content
    assert len(made) == 1 and snapshot(album.folder) == before
    os.rename(album.folder, album.folder.with_name("unplugged"))  # inside tmp_path
    album.media.previews._sources = (-1e9, {})
    assert album.get("raw.dng").content == r.content  # like a kept video
    assert code(album.get("a.jpg")) == (409, "source_disconnected")


def test_an_unreadable_picture_is_tried_again_and_leaves_nothing(album, monkeypatch):
    for _ in range(2):
        assert code(album.get("phone.heic")) == (404, "no_preview")
    assert transfer_files(album.media) == [] and album.media.previews.cache.failures() == set()
    monkeypatch.setattr(media_preview, "render_image", lambda source, size, out, **k: out.write(b"now it works"))
    assert album.get("phone.heic").content == b"now it works"


def test_only_indexed_pictures(album):
    put(album.folder / "new.jpg", jpeg_bytes())
    put(album.folder / "tool.exe", b"x")
    for path in ("new.jpg", "tool.exe", "missing.jpg"):
        assert code(album.get(path)) == (404, "not_found"), path
    assert code(get(album.client, "dir-0123456789abcdef", "a.jpg")) == (404, "not_found")
    assert code(album.get("clip.mp4")) == (400, "wrong_kind")
    assert transfer_files(album.media) == []


@pytest.mark.parametrize("path", TRAVERSAL + ["../x.jpg", "..\\x.jpg", "C:\\x.jpg", "\\\\server.invalid\\share\\x.jpg",
                                              "//server.invalid/share/x.jpg", "a.jpg:x.jpg"])
def test_no_way_out_of_the_source(album, path):
    put(album.folder.parent / "x.jpg", jpeg_bytes())
    assert code(album.get(path)) == (400, "invalid_path")


def test_changed_and_missing_files_not_even_as_a_304(album):
    etags = {name: album.get(name).headers["etag"] for name in ("a.jpg", "raw.dng")}
    for change, expected in ((lambda path: put(path, path.read_bytes() + b"x"), "index_outdated"),
                             (os.remove, "file_missing")):
        for name, etag in etags.items():
            change(album.folder / name)
            for headers in ({}, {"If-None-Match": etag}):
                assert code(album.get(name, **headers)) == (409, expected), name
    os.rename(album.folder, album.folder.with_name("unplugged"))  # inside tmp_path
    assert code(album.get("a.jpg")) == (409, "source_disconnected")  # just now


def test_another_content_has_another_etag(album):
    old = album.get("a.jpg").headers["etag"]
    put(album.folder / "a.jpg", jpeg_bytes((50, 40)))
    assert add_and_index(album.client, album.folder) == album.source
    r = album.get("a.jpg", **{"If-None-Match": old})
    assert r.status_code == 200 and r.headers["etag"] != old and image_of(r.content).size == (50, 40)


@windows_only
@pytest.mark.parametrize("path", NETWORK_PATHS)
def test_pictures_of_a_network_folder_are_never_looked_at(client, media, indexed, disk, path):  # noqa: F811
    move_to_network(media, indexed, path)
    assert code(get(client, indexed, "a.jpg")) == (409, "source_disconnected")
    # even if it were taken for a connected one
    media.provider._drives = lambda: [LocalSource(indexed, "share", path, "folder", None)]
    media.provider.folders = list
    media.previews._sources = (-1e9, {})
    etag = f'"{media.previews._item(indexed, "a.jpg").key("full")}"'
    for headers in ({}, {"If-None-Match": etag}):
        assert code(get(client, indexed, "a.jpg", **headers)) == (400, "not_local")
    assert disk == []


# ---------------------------------------------------------------- pictures of a phone
class PicturePhone(VideoPhone):
    """A dozen photos more, one that is too large and one that is not quite a photo."""

    def update(self):
        for i, path in enumerate(PICTURES):
            self.files.setdefault(f"p{i}", (CAMERA, os.path.basename(path), jpeg_bytes((64 + i, 48)), None))
        self.files.setdefault("large", (CAMERA, "large.jpg", large_photo(), None))
        self.files.setdefault("scan", (CAMERA, "scan.png", picture("PNG", (50, 60)), None))
        super().update()


@pytest.fixture
def s(tmp_path, manager, index, settings, scan_roots):
    setup = Player(tmp_path, PicturePhone())
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots, setup.media), base_url=BASE_URL)
    setup.full = lambda path, **headers: get(client, setup.phone.id, path, **headers)
    setup.same = lambda path, response: same(client, setup.phone.id, path, response)
    setup.pictures = lambda: [name for name in setup.files() if name.startswith("full-")]
    setup.name = lambda path: f"full-{setup.previews._item(setup.phone.id, path).key('full')}.jpg"
    yield setup
    if setup.phone.read_gate is not None:
        setup.phone.read_gate.set()
    setup.previews.cancel_frames_job()
    setup.previews.wait()


@pytest.mark.parametrize("in_memory", [True, False])
def test_a_phone_picture_is_transferred_once(s, monkeypatch, in_memory):
    if not in_memory:  # through a file
        monkeypatch.setattr(media_preview, "MTP_IN_MEMORY", 10)
    used, real, contents = set(), s.phone._opened, dict(s.phone.contents)

    class Watched:
        def __init__(self, dev):
            self.dev = dev

        def __getattr__(self, name):
            used.add(name)
            return getattr(self.dev, name)

    @contextmanager
    def opened():
        with real() as dev:
            yield Watched(dev)

    monkeypatch.setattr(s.phone, "_opened", opened)
    r = s.full(LARGE)
    img = image_of(r.content)
    assert (r.status_code, r.headers["content-type"], img.format) == (200, "image/jpeg", "JPEG")
    assert img.height == FULL_SIZE == 8192 > img.width  # upright
    assert img.getpixel((40, 100))[0] > 200 and img.getpixel((40, FULL_SIZE - 100))[2] > 200
    assert img.info["icc_profile"] == profile() and img.getexif().get(0x0112) is None
    assert s.files() == [s.name(LARGE)]
    assert s.same(LARGE, r) and s.full(LARGE).content == r.content and s.reads() == ["large"]
    s.unplug()
    assert s.full(LARGE).content == r.content and s.same(LARGE, r) and s.reads() == ["large"]
    assert code(s.full(SCAN)) == (409, "source_disconnected")
    assert used <= {"object_info", "children", "last_failures", "read"}  # only ever read
    assert s.phone.contents == contents


def test_every_phone_picture_is_made_into_a_jpeg(s):
    r = s.full(SCAN)
    assert (r.headers["content-type"], image_of(r.content).size) == ("image/jpeg", (50, 60))


@pytest.mark.parametrize("shift", range(1, 8))
def test_the_right_picture_after_plugging_in(s, shift):
    s.phone.replug(shift)
    for i in (3, 7):
        item = s.previews._item(s.phone.id, PICTURES[i])
        assert s.phone.object(item.entry["object_id"]) != f"p{i}"  # that id is something else now
        assert image_of(s.full(PICTURES[i]).content).size == (64 + i, 48)
    assert s.reads() == ["p3", "p7"]


def test_a_changed_phone_picture_is_not_transferred(s):
    s.phone.files["p0"] = (CAMERA, "p00.jpg", jpeg_bytes((9, 9)), None)
    s.phone.update()
    assert code(s.full(PICTURES[0])) == (409, "index_outdated") and s.reads() == [] and s.files() == []
    assert code(s.full(VIDEOS[0])) == (400, "wrong_kind")


@pytest.mark.parametrize("in_memory", [True, False])
def test_the_large_view_keeps_the_colour_profile(s, monkeypatch, in_memory):
    """Like the picture for zooming in, so the colours do not change when that takes its place."""
    if not in_memory:  # through a file
        monkeypatch.setattr(media_preview, "MTP_IN_MEMORY", 10)
    _key, data = s.view(LARGE)
    img = image_of(data)
    assert max(img.size) == VIEW_SIZE and img.info["icc_profile"] == profile() and s.files() == []
    assert img.info["icc_profile"] == image_of(s.full(LARGE).content).info["icc_profile"]


# -- how many stay
def test_the_pictures_looked_at_last_stay(s):
    for path in VIDEOS[:2]:
        s.play(path)
    videos = s.files()
    first = s.full(PICTURES[0])
    for path in PICTURES[1:FULL_KEPT]:
        s.full(path)
    assert len(s.pictures()) == FULL_KEPT == 10
    assert s.same(PICTURES[0], first)  # looked at again, so 1 and 2 have to go
    for path in PICTURES[FULL_KEPT:]:
        s.full(path)
    assert s.pictures() == sorted(s.name(path) for path in (PICTURES[0], *PICTURES[3:]))
    assert [name for name in s.files() if name not in s.pictures()] == videos and s.ready() == [0, 1]
    s.play(VIDEOS[2])  # nor do videos push out pictures, or forget which one was looked at last
    assert s.ready() == [1, 2] and len(s.pictures()) == FULL_KEPT
    s.full(PICTURES[1])
    assert s.name(PICTURES[3]) not in s.pictures() and s.name(PICTURES[0]) in s.pictures()


def test_none_after_a_restart(s):
    s.full(PICTURES[0])
    stranger = put(s.media.base / "tmp" / "full-size.jpg", b"not ours")
    assert len(s.pictures()) == 2
    s.restart()
    assert s.files() == [stranger.name]


# -- no room, broken transfers
def free_space(monkeypatch, s, free):
    """``free(names of the files in tmp)`` bytes are free."""
    monkeypatch.setattr(media_preview.shutil, "disk_usage", lambda path: SimpleNamespace(free=free(s.files())))


def test_no_room_is_known_before_the_transfer(s, monkeypatch):
    free_space(monkeypatch, s, lambda names: SPACE_RESERVE + FULL_BYTES - 1)
    assert code(s.full(PICTURES[0])) == (507, "insufficient_space") and s.phone.calls == [] and s.files() == []
    free_space(monkeypatch, s, lambda names: SPACE_RESERVE + FULL_BYTES)
    assert s.full(PICTURES[0]).status_code == 200
    monkeypatch.setattr(media_preview, "MTP_IN_MEMORY", 10)  # now there has to be room for the transfer as well
    assert code(s.full(PICTURES[1])) == (507, "insufficient_space") and s.reads() == ["p0"]


def test_pictures_make_room_before_videos(s, monkeypatch):
    for path in VIDEOS[:2]:
        s.play(path)
    for path in PICTURES[:4]:
        s.full(path)
    enough = SPACE_RESERVE + FULL_BYTES
    free_space(monkeypatch, s, lambda names: enough if len(names) <= 4 else 0)
    assert s.full(PICTURES[4]).status_code == 200
    assert s.pictures() == sorted(map(s.name, PICTURES[2:5])) and s.ready() == [0, 1]
    free_space(monkeypatch, s, lambda names: enough if len(names) <= 1 else 0)
    assert s.full(PICTURES[5]).status_code == 200
    assert s.pictures() == [s.name(PICTURES[5])] and s.ready() == [1]


@pytest.mark.parametrize("in_memory", [True, False])
@pytest.mark.parametrize("broken", ["error", "short"])
def test_a_transfer_that_breaks_off_leaves_nothing(s, monkeypatch, in_memory, broken):
    if not in_memory:
        monkeypatch.setattr(media_preview, "MTP_IN_MEMORY", 10)
    content = s.phone.contents["large"]
    if broken == "error":
        s.phone.fail_at = 2048
    else:
        s.phone.contents["large"] = content[:2048]  # the phone still says it has the whole size
    assert code(s.full(LARGE)) == (503, "device_error")
    assert s.files() == [] and s.previews.cache.failures() == set()
    s.phone.fail_at, s.phone.contents["large"] = None, content
    assert s.full(LARGE).status_code == 200


def test_a_broken_phone_picture_is_no_preview(s):
    s.phone.contents["p0"] = b"x" * len(s.phone.contents["p0"])
    for _ in range(2):
        assert code(s.full(PICTURES[0])) == (404, "no_preview")
    assert s.files() == [] and s.reads() == ["p0", "p0"] and s.previews.cache.failures() == set()


def test_an_incomplete_file_never_has_the_final_name(s, monkeypatch):
    seen, real = [], os.replace

    def replace(old, new):
        seen.append((s.pictures(), (s.media.base / "tmp" / os.path.basename(old)).read_bytes()))
        return real(old, new)

    monkeypatch.setattr(media_preview.os, "replace", replace)
    r = s.full(PICTURES[0])
    assert seen == [([], r.content)] and s.files() == [s.name(PICTURES[0])]


# -- at the same time
def at_once(*calls) -> list:
    """The results of all calls, started together."""
    results, barrier = [None] * len(calls), threading.Barrier(len(calls))

    def work(i):
        barrier.wait(5)
        results[i] = calls[i]()

    threads = [threading.Thread(target=work, args=(i,)) for i in range(len(calls))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return results


def test_the_same_picture_asked_for_at_once_is_transferred_once(s):
    results = at_once(*[lambda: s.full(LARGE)] * 8)
    assert {r.status_code for r in results} == {200} and len({r.content for r in results}) == 1
    assert s.reads() == ["large"] and s.files() == [s.name(LARGE)] and s.previews._making == set()


def test_a_failed_request_does_not_take_the_others_with_it(s, monkeypatch):
    failures = [media_preview._Failed("only once")]

    def render(*args, **kwargs):
        if failures:
            raise failures.pop()
        return render_image(*args, **kwargs)

    monkeypatch.setattr(media_preview, "render_image", render)
    results = at_once(*[lambda: s.full(PICTURES[0])] * 4)
    assert sorted(r.status_code for r in results) == [200, 200, 200, 404] and s.reads() == ["p0", "p0"]


def test_pictures_are_sent_while_others_push_them_out(s, monkeypatch):
    monkeypatch.setattr(media_preview, "FULL_KEPT", 1)
    results = at_once(*[lambda path=path: s.full(path) for path in PICTURES[:6] * 3])
    assert [r.status_code for r in results] == [200] * 18
    assert [image_of(r.content).width for r in results] == [64 + i for i in range(6)] * 3
    assert len(s.files()) == 1


def test_the_cache_is_cleared_while_a_picture_is_made(s, monkeypatch):
    real = s.previews.cache.keep
    monkeypatch.setattr(s.previews.cache, "keep", lambda *a: s.previews.clear_cache() or real(*a))
    assert s.full(PICTURES[0]).status_code == 200 and s.files() == []


def test_a_busy_phone_is_waited_for_longer_than_for_the_large_view(s, monkeypatch):
    assert media_preview.FULL_WAIT >= 10 * media_preview.DEVICE_WAIT
    monkeypatch.setattr(media_preview, "DEVICE_WAIT", 0.01)
    results = []
    with wpd.LOCK:  # reentrant, so ask from another thread
        monkeypatch.setattr(media_preview, "FULL_WAIT", 0.05)
        worker = threading.Thread(target=lambda: results.append(s.full(PICTURES[0])))
        worker.start()
        worker.join(10)
        assert code(results.pop()) == (503, "device_busy") and s.phone.calls == []
        monkeypatch.setattr(media_preview, "FULL_WAIT", 10)
        worker = threading.Thread(target=lambda: results.append(s.full(PICTURES[0])))
        worker.start()
        worker.join(0.3)
        assert worker.is_alive()
    worker.join(10)
    assert results[0].status_code == 200


def test_a_kept_picture_that_vanished_is_made_again(s):
    r = s.full(PICTURES[0])
    os.remove(s.media.base / "tmp" / s.name(PICTURES[0]))
    assert s.full(PICTURES[0]).content == r.content and s.reads() == ["p0", "p0"]


def test_nothing_is_kept_outside_of_the_data_folder(s, tmp_path):
    write(tmp_path / "other" / "x", 1)
    before = {p for p in tmp_path.rglob("*")}
    s.full(PICTURES[0])
    new = {p for p in tmp_path.rglob("*")} - before
    assert {p.name for p in new if p.is_file()} == {s.name(PICTURES[0])}
    assert all(s.media.base in p.parents for p in new)
