"""HEIC and HEIF pictures (1.3.1): pi-heif (a decoder only) teaches Pillow the format, so they get a tile, a large
view and a picture for zooming in, on drives and from phones: upright, turned once, with their colour profile.

data/turned_p3.heic (2,937 bytes) was painted, not taken: 640 x 480 as stored, its quarters red | green over
blue | yellow, saved the way an iPhone saves a photo taken on its side: the HEIF turns it by 90 degrees (an irot
box) and its EXIF says the same (orientation 6). Upright it is 480 x 640, blue | red over yellow | green; turned
twice or not at all it is 640 x 480. It carries a colour profile written for it: the Display P3 primaries (D50, as
in Apple's profile) with gamma 2.2, "Display P3 (SizeSeekerWeb test)". It was made once, in a venv of its own with
pillow-heif 1.9.0 (libheif 1.23.7 with the x265 encoder, which is GPL and therefore never in the app's venv):
Image.new and paste, Image.Exif with 0x0112 = 6 and 0x010F (Make) = "SizeSeekerWeb test", then
img.save(path, "HEIF", quality=90, exif=exif.tobytes(), icc_profile=profile).

Before 1.3.1 every picture of such a file failed and was remembered so; these failures do not count any more, the
others and everything cached stay valid. Without pi-heif the app is as before.
"""

import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path

import pi_heif
import pytest
from PIL import Image, ImageCms

from sizeseekerweb import media_preview
from sizeseekerweb.media_preview import (
    FULL_SIZE,
    NO_THUMBNAIL,
    THUMB_SIZE,
    VIEW_SIZE,
    NoPreviewError,
    _Failed,
    render_image,
)

from .test_media_index import index_folder
from .test_media_phone import CAMERA, Phone, Setup, colour
from .test_media_preview import image_of, jpeg_bytes, previews_for, put

ROOT = Path(__file__).resolve().parent.parent
HEIC = (Path(__file__).parent / "data" / "turned_p3.heic").read_bytes()
PROFILE = pi_heif.open_heif(io.BytesIO(HEIC)).info["icc_profile"]  # as it is in the file
RED, GREEN, BLUE, YELLOW, MAGENTA = (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0), (255, 0, 255)
UPRIGHT = {"top left": BLUE, "top right": RED, "bottom left": YELLOW, "bottom right": GREEN}
LIMIT = Image.MAX_IMAGE_PIXELS
BOMB = "unreadable: DecompressionBombError"


def corners(img: Image.Image) -> dict:
    """The colours near the corners, each channel rounded to 0 or 255."""
    img = img.convert("RGB")
    w, h = img.size
    inset = max(4, w // 16)
    points = {"top left": (inset, inset), "top right": (w - 1 - inset, inset),
              "bottom left": (inset, h - 1 - inset), "bottom right": (w - 1 - inset, h - 1 - inset)}
    return {name: tuple(255 if c > 160 else 0 if c < 90 else c for c in img.getpixel(point))
            for name, point in points.items()}


def upright(data: bytes, size: tuple[int, int], profile: bool) -> None:
    """``data`` is the test picture as a JPEG of ``size``: turned once, with its profile or without one."""
    img = image_of(data)
    assert (img.format, img.mode, img.size) == ("JPEG", "RGB", size)
    assert corners(img) == UPRIGHT
    assert img.info.get("icc_profile") == (PROFILE if profile else None)


def key_of_1_3_0(item, kind: str) -> str:
    """The cache key as 1.3.0 made it, written out here on purpose."""
    fields = [item.source_id, item.path, item.entry["size"], item.entry["mtime"], kind] + ([2] if kind == "view" else [])
    return hashlib.sha256(json.dumps(fields).encode("utf-8", "surrogatepass")).hexdigest()[:40]


def stored_orientation(exif: bytes) -> int | None:
    data = Image.Exif()
    data.load(exif[6:] if exif.startswith(b"Exif\0\0") else exif)
    return data.get(0x0112)


def test_the_test_picture_is_turned_by_the_heif_and_by_its_exif():
    stored = pi_heif.open_heif(io.BytesIO(HEIC))  # neither turned nor its EXIF changed, unlike Image.open
    assert len(HEIC) < 100_000 and b"irot" in HEIC
    assert stored_orientation(stored.info["exif"]) == 6
    assert PROFILE[16:20] == b"RGB " and PROFILE != ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    assert ImageCms.getProfileDescription(ImageCms.ImageCmsProfile(io.BytesIO(PROFILE))).strip() == \
        "Display P3 (SizeSeekerWeb test)"


# ---------------------------------------------------------------- drives and folders of the PC
@pytest.mark.parametrize("name", ["IMG_0001.heic", "IMG_0002.HEIF"])
def test_a_heic_gets_a_tile_a_large_view_and_a_picture_for_zooming_in(media, tmp_path, name):
    put(tmp_path / "pics" / name, HEIC)
    previews = previews_for(media)
    source = index_folder(media, tmp_path / "pics")
    upright(previews.thumb(source, name)[1], (240, 320), profile=False)  # tiles have none, as ever
    upright(previews.view(source, name)[1], (480, 640), profile=True)  # never enlarged
    _key, media_type, data = previews.full(source, name)
    assert media_type == "image/jpeg"
    upright(data, (480, 640), profile=True)
    assert Image.MAX_IMAGE_PIXELS == LIMIT


# ---------------------------------------------------------------- phones
class HeicPhone(Phone):
    def __init__(self):
        super().__init__()
        self.files["heic"] = (CAMERA, "20251224_101500.heic", HEIC, jpeg_bytes((96, 128), MAGENTA))  # its own tile
        self.files["heic2"] = (CAMERA, "20251224_101501.heic", HEIC + b"\0", None)
        self.update()


def test_a_heic_on_a_phone_is_seen_and_zoomed_into(tmp_path):
    s = Setup(tmp_path, HeicPhone())
    path = f"{CAMERA}/20251224_101500.heic"
    try:
        assert colour(s.thumb(path)) == MAGENTA  # the phone's thumbnail, never the whole file
        assert ("read", "heic") not in s.phone.calls
        upright(s.view(path)[1], (480, 640), profile=True)
        _key, media_type, data = s.previews.full(s.phone.id, path)
        assert media_type == "image/jpeg"
        upright(data, (480, 640), profile=True)
    finally:
        s.previews.wait()


# ---------------------------------------------------------------- what earlier versions remembered
def test_only_the_failures_of_heic_pictures_are_forgotten(media, tmp_path, monkeypatch):
    folder = tmp_path / "pics"
    put(folder / "photo.heic", HEIC)
    put(folder / "broken.jpg", b"\xff\xd8\xff\xe0" + bytes(200))
    put(folder / "plain.jpg", jpeg_bytes((640, 480), RED))
    previews = previews_for(media)
    source = index_folder(media, folder)
    heic, broken, plain = (previews._item(source, name) for name in ("photo.heic", "broken.jpg", "plain.jpg"))
    cache = previews.cache  # as 1.3.0 left it:
    for kind in ("thumb", "view"):
        cache.set_failure(key_of_1_3_0(heic, kind), "unsupported_format")
        cache.set_failure(key_of_1_3_0(broken, kind), "unreadable: OSError")
    old_tile = jpeg_bytes((32, 24), BLUE)
    cache.store(key_of_1_3_0(plain, "thumb"), lambda out: put(Path(out), old_tile), plain.path)
    assert previews.missing(source) == 1  # the run that goes on after the start makes the tile of the HEIC

    rendered, real = [], render_image
    monkeypatch.setattr(media_preview, "render_image", lambda source_, *a, **k: rendered.append(source_) or real(
        source_, *a, **k))
    for kind in ("thumb", "view"):
        with pytest.raises(NoPreviewError) as caught:
            getattr(previews, kind)(source, "broken.jpg")
        assert caught.value.reason == "unreadable: OSError"  # still remembered
    assert previews.thumb(source, "plain.jpg")[1] == old_tile  # still cached
    assert rendered == []
    upright(previews.thumb(source, "photo.heic")[1], (240, 320), profile=False)
    upright(previews.view(source, "photo.heic")[1], (480, 640), profile=True)
    assert len(rendered) == 2 and previews.missing(source) == 0


def test_the_tile_a_phone_gave_of_a_heic_stays(tmp_path):
    s = Setup(tmp_path, HeicPhone())
    tile, other = f"{CAMERA}/20251224_101500.heic", f"{CAMERA}/20251224_101501.heic"
    old_tile = jpeg_bytes((96, 128), YELLOW)
    item = s.previews._item(s.phone.id, tile)
    s.previews.cache.store(key_of_1_3_0(item, "thumb"), lambda out: put(Path(out), old_tile), tile)
    s.previews.cache.set_failure(key_of_1_3_0(item, "view"), "unsupported_format")  # made of the whole file
    s.previews.cache.set_failure(key_of_1_3_0(s.previews._item(s.phone.id, other), "thumb"), NO_THUMBNAIL)
    try:
        assert s.thumb(tile)[1] == old_tile
        with pytest.raises(NoPreviewError) as caught:
            s.thumb(other)
        assert caught.value.reason == NO_THUMBNAIL  # the phone had none: no decoder changes that
        assert [call for call in s.phone.calls if call[0] == "thumbnail"] == []  # the phone was not asked
        upright(s.view(tile)[1], (480, 640), profile=True)
    finally:
        s.previews.wait()


def test_a_broken_heic_is_remembered_and_not_tried_again(media, tmp_path, monkeypatch):
    put(tmp_path / "pics" / "cut.heic", HEIC[:len(HEIC) // 2])
    previews = previews_for(media)
    source = index_folder(media, tmp_path / "pics")
    for kind in ("thumb", "view"):
        with pytest.raises(NoPreviewError):
            getattr(previews, kind)(source, "cut.heic")
    calls = []
    monkeypatch.setattr(media_preview, "render_image", lambda *a, **k: calls.append(a))
    for kind in ("thumb", "view"):
        with pytest.raises(NoPreviewError):
            getattr(previews, kind)(source, "cut.heic")
    assert calls == [] and previews.missing(source) == 0


# ---------------------------------------------------------------- limits
@pytest.mark.filterwarnings("ignore::PIL.Image.DecompressionBombWarning")  # between the limit and twice it
@pytest.mark.parametrize("size, options", [
    (THUMB_SIZE, {}), (VIEW_SIZE, {"keep_profile": True}), (FULL_SIZE, {"keep_profile": True, "zoom": True})])
def test_a_heic_is_read_whole_so_pillows_own_limit_counts(monkeypatch, size, options):
    """Like a PNG: Pillow fails above twice its limit, the 307,200 pixels of the test picture."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 307_200 // 2 - 1)
    with pytest.raises(_Failed) as caught:
        render_image(io.BytesIO(HEIC), size, io.BytesIO(), **options)
    assert str(caught.value) == BOMB and Image.MAX_IMAGE_PIXELS == 307_200 // 2 - 1
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 307_200 // 2)
    out = io.BytesIO()
    render_image(io.BytesIO(HEIC), size, out, **options)
    assert corners(image_of(out.getvalue())) == UPRIGHT
    assert pi_heif.options.DISABLE_SECURITY_LIMITS is False  # libheif's own limits stay, too


# ---------------------------------------------------------------- without pi-heif
WITHOUT = """
import io, sys
sys.modules[sys.argv[1]] = None  # cannot be imported
from sizeseekerweb import media_preview
from PIL import Image
print(media_preview.cache_key("dir-1", "DCIM/a.HEIC", 10, 2.5, "thumb"))
print(media_preview.cache_key("dir-1", "DCIM/a.HEIC", 10, 2.5, "view"))
try:
    media_preview.render_image(io.BytesIO(open(sys.argv[2], "rb").read()), 320, io.BytesIO())
except media_preview._Failed as exc:
    print(exc)
print("HEIF" in Image.OPEN)
"""


@pytest.mark.parametrize("missing", ["pi_heif", "_pi_heif"])  # not installed, or its DLLs do not load
def test_without_pi_heif_everything_is_as_before(missing):
    out = subprocess.run([sys.executable, "-c", WITHOUT, missing, str(Path(__file__).parent / "data" / "turned_p3.heic")],
                         cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    entry = {"path": "DCIM/a.HEIC", "size": 10, "mtime": 2.5}
    item = type("Item", (), {"source_id": "dir-1", "path": entry["path"], "entry": entry})()
    assert out.stdout.split("\n")[:4] == [key_of_1_3_0(item, "thumb"), key_of_1_3_0(item, "view"),
                                          "unsupported_format", "False"]
