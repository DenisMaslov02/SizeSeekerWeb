"""The large view (VIEW_SIZE) keeps the colour profile of a photo, like the original for zooming in does:
the colours no longer change when the original takes its place. Tiles stay as they are."""

import hashlib
import io
import json
from pathlib import Path

from PIL import Image, ImageCms

from sizeseekerweb.media_preview import THUMB_SIZE, VIEW_SIZE

from .test_media_index import index_folder
from .test_media_preview import image_of, previews_for, put

PROFILE = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()  # a real one, header "RGB "


def photo(size=(2000, 1500), mode="RGB", color=(200, 30, 30), form="JPEG") -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, form, icc_profile=PROFILE)
    return out.getvalue()


def old_key(item, kind: str) -> str:
    """The cache key as it was made before E6, written out here on purpose."""
    raw = json.dumps([item.source_id, item.path, item.entry["size"], item.entry["mtime"], kind])
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:40]


def album(media, tmp_path):
    folder = tmp_path / "pics"
    put(folder / "p3.jpg", photo())
    put(folder / "clear.png", photo(mode="RGBA", color=(0, 0, 255, 128), form="PNG"))
    plain = io.BytesIO()
    Image.new("RGB", (40, 30), (9, 9, 9)).save(plain, "JPEG")
    put(folder / "plain.jpg", plain.getvalue())
    return previews_for(media), index_folder(media, folder)


def test_the_large_view_keeps_the_colour_profile(media, tmp_path):
    previews, source = album(media, tmp_path)
    for path in ("p3.jpg", "clear.png"):
        _key, data = previews.view(source, path)
        img = image_of(data)
        assert (img.format, img.mode, max(img.size)) == ("JPEG", "RGB", VIEW_SIZE), path
        assert img.info.get("icc_profile") == PROFILE, path
    assert "icc_profile" not in image_of(previews.view(source, "plain.jpg")[1]).info  # none to keep


def test_tiles_stay_without_a_profile_and_keep_their_key(media, tmp_path):
    previews, source = album(media, tmp_path)
    for path in ("p3.jpg", "clear.png"):
        key, data = previews.thumb(source, path)
        img = image_of(data)
        assert max(img.size) == THUMB_SIZE and "icc_profile" not in img.info, path
        assert key == old_key(previews._item(source, path), "thumb")  # tiles made before are still found


def test_a_large_view_cached_before_is_not_sent(media, tmp_path):
    previews, source = album(media, tmp_path)
    item = previews._item(source, "p3.jpg")
    stale = io.BytesIO()
    Image.new("RGB", (16, 12), (0, 255, 0)).save(stale, "JPEG")  # as made before: without the profile
    previews.cache.store(old_key(item, "view"), lambda out: put(Path(out), stale.getvalue()), item.path)
    failed = previews._item(source, "clear.png")
    previews.cache.set_failure(old_key(failed, "view"), "unreadable: OSError")
    assert previews.cache.get(old_key(item, "view")) == stale.getvalue()  # it is really there
    key, data = previews.view(source, "p3.jpg")
    assert key != old_key(item, "view") and data != stale.getvalue()
    assert image_of(data).info.get("icc_profile") == PROFILE and max(image_of(data).size) == VIEW_SIZE
    assert image_of(previews.view(source, "clear.png")[1]).info.get("icc_profile") == PROFILE  # tried again
