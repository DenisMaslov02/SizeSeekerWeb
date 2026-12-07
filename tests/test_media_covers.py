"""Pictures and numbers of folders: from the cache only, and for target folders counted within limits."""

import os
import sys

import pytest

from sizeseekerweb import media_plan, media_preview, wpd
from sizeseekerweb.media_index import FolderNotFoundError
from sizeseekerweb.media_plan import SUMMARY_SECONDS, TargetBrowser
from sizeseekerweb.media_preview import NotCachedError, cache_key
from sizeseekerweb.media_sources import FileItem, FolderListing

from .conftest import make_junction, write
from .test_media_api import TRAVERSAL, add_and_index
from .test_media_index import MTIME
from .test_media_phone import CAMERA, GOPRO, RED, YELLOW, Phone, Setup, colour
from .test_media_plan import browse, targets, tile  # noqa: F401
from .test_media_preview import image_of, jpeg_bytes, put

GREEN, BLUE = (0, 255, 0), (0, 0, 255)
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows attributes")


# ---------------------------------------------------------------- folders of a source
@pytest.fixture
def untouchable(tmp_path, monkeypatch):
    """An indexed phone with all its tiles in the cache, where every further access is an error."""
    s = Setup(tmp_path, Phone())
    s.run()
    s.previews._sources = (-1e9, {})  # no remembered list of sources

    def touched(*_args, **_kwargs):
        pytest.fail("asked the phone, the list of devices or ffmpeg")

    for name in ("open", "walk", "space"):
        monkeypatch.setattr(s.phone, name, touched)
    monkeypatch.setattr(s.media.provider, "sources", touched)
    monkeypatch.setattr(s.previews, "_ensure_thumb", touched)
    monkeypatch.setattr(s.previews, "_run_tool", touched)
    monkeypatch.setattr(wpd, "list_devices", touched)
    return s


def test_cover_comes_from_the_cache_and_never_from_the_phone(untouchable):
    s = untouchable
    assert colour(s.previews.folder_cover(s.phone.id, GOPRO)) == YELLOW
    assert colour(s.previews.folder_cover(s.phone.id, "")) == RED  # from further down
    with wpd.LOCK:  # also while a transfer holds the phone
        assert s.previews.folder_cover(s.phone.id, CAMERA)
    s.previews.cache.clear()
    for folder in ("", CAMERA, GOPRO):
        with pytest.raises(NotCachedError):
            s.previews.folder_cover(s.phone.id, folder)
    assert s.previews.cache.keys() == set()


def test_cover_uses_the_tile_that_is_there(untouchable):
    s = untouchable
    for name in ("red.jpg", "green.jpg"):
        s.previews.cache.path(s.previews._item(s.phone.id, f"{CAMERA}/{name}").key("thumb")).unlink()
    assert colour(s.previews.folder_cover(s.phone.id, CAMERA)) == BLUE


def test_cover_of_a_tile_that_disappears_while_it_is_looked_up(untouchable, monkeypatch):
    s = untouchable
    monkeypatch.setattr(s.previews.cache, "has", lambda key: True)
    s.previews.cache.clear()
    with pytest.raises(NotCachedError):
        s.previews.folder_cover(s.phone.id, CAMERA)


def test_unknown_folders_and_sources_have_no_cover(untouchable):
    s = untouchable
    for source_id, folder in ((s.phone.id, "Phone/DCIM/Cam"), ("vol-deadbeef", "DCIM")):
        with pytest.raises(FolderNotFoundError):
            s.previews.folder_cover(source_id, folder)


def test_files_of_a_folder_come_first_and_neighbours_never(tmp_path):
    phone = Phone()
    phone.listings = [FolderListing("", None, [FileItem("top.jpg", 1, MTIME, "t")])] + [
        FolderListing(path, path, [FileItem(f"{i}.jpg", 1, MTIME, f"f{i}")])
        for i, path in enumerate(("a", "a/sub", "a/sub/deep", "a b", "a-", "a0", "ab", "a/Ä", "Z"))]
    s = Setup(tmp_path, phone)

    def below(folder):
        seen = []
        s.media.first_file(phone.id, folder, lambda path, size, mtime: seen.append(path))
        return seen

    assert below("a") == ["a/0.jpg", "a/sub/1.jpg", "a/sub/deep/2.jpg", "a/Ä/7.jpg"]
    assert below("a/sub") == ["a/sub/1.jpg", "a/sub/deep/2.jpg"]
    assert below("")[0] == "top.jpg" and len(below("")) == 10


def test_many_misses_read_the_cache_folder_once(tmp_path, monkeypatch):
    phone = Phone()
    phone.listings = [FolderListing("", None, []), FolderListing("many", "m", [
        FileItem(f"{i:04}.jpg", 1, MTIME, f"f{i}") for i in range(1000)])]
    s = Setup(tmp_path, phone)
    cache = s.previews.cache
    cache.ensure()
    key = cache_key(phone.id, "many/0999.jpg", 1, MTIME, "thumb")
    cache.path(key).write_bytes(b"tile")
    single, listed = [], []
    has, keys = cache.has, cache.keys
    monkeypatch.setattr(cache, "has", lambda k: single.append(k) or has(k))
    monkeypatch.setattr(cache, "keys", lambda: listed.append(1) or keys())
    assert s.previews.folder_cover(phone.id, "many") == (key, b"tile")
    assert len(single) == media_preview.LOOKUP_MISSES and len(listed) == 1


def test_cover_endpoint(client, media, tmp_path):
    put(tmp_path / "cam" / "DCIM" / "a.jpg", jpeg_bytes((400, 300), GREEN))
    put(tmp_path / "cam" / "Notes" / "b.mp4", b"no tile without ffmpeg")
    source_id = add_and_index(client, tmp_path / "cam")
    media.previews.wait()

    def cover(path, **headers):
        return client.get("/api/media/cover", params={"source": source_id, "path": path}, headers=headers)

    assert client.get("/api/media/thumb", params={"source": source_id, "path": "DCIM/a.jpg"}).status_code == 200
    (tmp_path / "cam" / "DCIM" / "a.jpg").unlink()  # not needed any more
    r = cover("DCIM")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and image_of(r.content).size == (320, 240)
    assert cover("DCIM", **{"If-None-Match": r.headers["etag"]}).status_code == 304
    for path, status, code in (("Notes", 404, "not_cached"), ("DCI", 404, "not_found"), ("DCIM/a.jpg", 404, "not_found")):
        r = cover(path)
        assert (r.status_code, r.json()["detail"]["code"]) == (status, code), path
    for path in TRAVERSAL:
        assert cover(path).status_code == 400, path


# ---------------------------------------------------------------- target folders
def summary(client, path) -> dict:
    r = client.get("/api/media/browse/summary", params={"path": str(path)})
    assert r.status_code == 200, r.text
    return r.json()


def test_summary_counts_media_with_subfolders(client, targets):  # noqa: F811
    put(targets / "Urlaub 10" / "Tag 1" / "c.mp4", b"c" * 70)
    assert summary(client, targets / "Urlaub 10") == {
        "path": str(targets / "Urlaub 10"), "media": 2, "bytes": 75, "complete": True, "cover": None}
    assert summary(client, targets / "Urlaub 2")["media"] == 0
    whole = summary(client, targets)
    assert whole["media"] == 4 and whole["bytes"] == 775 + (targets / "a.jpg").stat().st_size


@windows_only
def test_summary_leaves_out_what_browsing_leaves_out(client, targets):  # noqa: F811
    import ctypes

    folder = targets / "Urlaub 2"
    for name in ("hidden", "$RECYCLE.BIN", "System Volume Information", "shown"):
        write(folder / name / "x.jpg", 5)
    write(folder / "hidden.jpg", 5)
    for name in ("hidden", "hidden.jpg"):
        assert ctypes.windll.kernel32.SetFileAttributesW(str(folder / name), 0x2)
    assert make_junction(folder / "junction", targets / "Urlaub 10")
    result = summary(client, folder)
    assert (result["media"], result["bytes"], result["complete"]) == (1, 5, True)


def test_summary_stops_at_its_limits_and_says_so(client, media, targets, monkeypatch):  # noqa: F811
    for i in range(10):
        write(targets / "Urlaub 2" / f"{i}.jpg", 1)
    monkeypatch.setattr(media_plan, "SUMMARY_ENTRIES", 10)
    assert summary(client, targets / "Urlaub 2")["complete"] is True
    monkeypatch.setattr(media_plan, "SUMMARY_ENTRIES", 9)
    result = summary(client, targets / "Urlaub 2")
    assert (result["media"], result["complete"]) == (9, False)
    monkeypatch.undo()

    now = [0.0]

    def clock():
        now[0] += SUMMARY_SECONDS / 5
        return now[0]

    result = TargetBrowser(media.previews, clock=clock).summary(str(targets / "Urlaub 2"), lambda p: p)
    assert 0 < result["media"] < 10 and result["complete"] is False


def test_summary_with_an_unreadable_subfolder_is_not_complete(client, targets, monkeypatch):  # noqa: F811
    real = os.scandir

    def scandir(path):
        if str(path).endswith("Urlaub 10"):
            raise PermissionError
        return real(path)

    monkeypatch.setattr(media_plan.os, "scandir", scandir)
    result = summary(client, targets)
    assert (result["media"], result["complete"]) == (2, False)
    r = client.get("/api/media/browse/summary", params={"path": str(targets / "Urlaub 10")})
    assert (r.status_code, r.json()["detail"]["code"]) == (403, "access_denied")


def test_summary_checks_the_path_like_browse(client, targets, monkeypatch):  # noqa: F811
    for path, status, code in (("", 400, "invalid_path"), ("relative", 400, "invalid_path"),
                               (str(targets / "missing"), 404, "not_found"), (str(targets / "a.jpg"), 404, "not_found")):
        r = client.get("/api/media/browse/summary", params={"path": path})
        assert (r.status_code, r.json()["detail"]["code"]) == (status, code), path
    monkeypatch.setattr(media_plan, "drive_type", lambda p: "network")
    r = client.get("/api/media/browse/summary", params={"path": str(targets)})
    assert (r.status_code, r.json()["detail"]["code"]) == (400, "not_local")


def no_new_tiles(media, monkeypatch) -> None:
    monkeypatch.setattr(media.previews, "_ensure_thumb", lambda *a, **k: pytest.fail("made a tile"))


def test_cover_of_a_target_folder_is_a_tile_made_before(client, media, targets, monkeypatch):  # noqa: F811
    assert summary(client, targets)["cover"] is None  # looking for one makes none
    [photo] = [f for f in browse(client, targets)["files"] if f["name"] == "a.jpg"]
    made = tile(client, photo["token"])
    no_new_tiles(media, monkeypatch)
    cover = summary(client, targets.parent)["cover"]
    (targets / "a.jpg").unlink()  # the token stands for the tile, not for the file
    r = tile(client, cover)
    assert r.status_code == 200 and r.content == made.content
    media.previews.cache.clear()
    r = tile(client, cover)
    assert (r.status_code, r.json()["detail"]["code"]) == (404, "not_cached")


def test_cover_of_a_target_folder_inside_an_indexed_source(client, media, targets, monkeypatch):  # noqa: F811
    put(targets / "Urlaub 10" / "Tag 1" / "c.jpg", jpeg_bytes((400, 300), BLUE))
    source_id = add_and_index(client, targets)
    media.previews.wait()
    made = client.get("/api/media/thumb", params={"source": source_id, "path": "Urlaub 10/Tag 1/c.jpg"})
    assert made.status_code == 200
    no_new_tiles(media, monkeypatch)
    for folder in (targets / "Urlaub 10", targets / "Urlaub 10" / "Tag 1"):
        assert tile(client, summary(client, folder)["cover"]).content == made.content
    assert summary(client, targets / "Urlaub 2")["cover"] is None


def test_browse_says_where_the_order_comes_from(client, targets):  # noqa: F811
    assert [browse(client, targets)[k] for k in ("sort", "scheme")] == ["auto", None]
    for name in ("GX010141.MP4", "GX010142.MP4"):
        write(targets / "Urlaub 2" / name, 1)
    assert [browse(client, targets / "Urlaub 2")[k] for k in ("sort", "scheme")] == ["auto", "gopro"]
