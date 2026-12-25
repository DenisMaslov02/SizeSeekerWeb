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

A damaged HEIC is unreadable like a broken JPEG, remembered so, and never ends the app. The damaged files are made of
the test picture while the tests run.
"""

import hashlib
import io
import json
import os
import struct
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

from .test_media_api import add_and_index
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


# ---------------------------------------------------------------- damaged files
# pi-heif 1.4.0 makes Python strings of the type and the content type of each metadata item of a picture
# (PyUnicode_FromString) without looking at the result: a name that is no UTF-8 ended the whole process with an
# access violation as soon as the file was opened. So the boxes are read first, and pi-heif never sees such a file,
# nor one whose boxes cannot be read cleanly.
REFUSED = "unreadable: UnsafeHeifError"


def exif_type_at() -> int:
    """Where the item type "Exif" of the test picture is: in its 'infe' box (meta/iinf), before the data (mdat)."""
    at = HEIC.index(b"Exif", HEIC.index(b"iinf"))
    assert at < HEIC.index(b"mdat")
    return at


def changed(data: bytes, at: int, new: bytes) -> bytes:
    return data[:at] + new + data[at + len(new):]


def exif_type(new: bytes) -> bytes:
    """The test picture with the item type of its Exif item made ``new``."""
    return changed(HEIC, exif_type_at(), new)


def as_version_0(strings: bytes) -> bytes:
    """The 'infe' box of the Exif item in version 0, in its 21 bytes: item ID, protection index, then ``strings``
    (name, content type, ...) in place of the type and the name."""
    assert len(strings) == 5
    infe = exif_type_at() - 16  # size, "infe", version and flags, item ID, protection index, type
    return changed(HEIC, infe + 8, b"\0\0\0\0" + HEIC[infe + 12:infe + 16] + strings)


def moved(data: bytearray, by: int) -> bytes:
    """``data`` whose items (in mdat) are ``by`` bytes further back than in the test picture, iloc made to say so.
    The test picture's iloc: version 0, offsets of 4 bytes; per item ID, data reference, base offset, extents."""
    iloc = data.index(b"iloc") + 4
    assert data[iloc:iloc + 6] == b"\0\0\0\0\x44\x40"
    pos = iloc + 8
    for _ in range(struct.unpack(">H", data[iloc + 6:iloc + 8])[0]):
        data[pos + 4:pos + 8] = struct.pack(">I", struct.unpack(">I", data[pos + 4:pos + 8])[0] + by)
        pos += 10 + 8 * struct.unpack(">H", data[pos + 8:pos + 10])[0]
    return bytes(data)


def as_mime_item(content_type: bytes) -> bytes:
    """The Exif item made a 'mime' item of ``content_type``, as an XMP is: its 'infe' box, and the iinf and meta
    around it, grow by the content type; mdat moves back as much."""
    at = exif_type_at()
    extra = content_type + b"\0"
    data = bytearray(exif_type(b"mime"))
    data[at + 5:at + 5] = extra  # after the empty name
    for name in (b"infe", b"iinf", b"meta"):  # the nearest of each before the type
        box = data.rindex(name, 0, at) - 4
        data[box:box + 4] = struct.pack(">I", struct.unpack(">I", data[box:box + 4])[0] + len(extra))
    return moved(data, len(extra))


def with_header(data: bytes, box: bytes, header: bytes) -> bytes:
    """``data`` with the first box of type ``box`` (meta or mdat) under a new ``header``."""
    at = data.index(box) - 4
    return moved(bytearray(data[:at] + header + data[at + 8:]), len(header) - 8)


def of_64_bits(data: bytes, box: bytes) -> bytes:
    """The first box of type ``box`` with a size of 64 bits (size 1, then the size after the type)."""
    at = data.index(box) - 4
    return with_header(data, box, struct.pack(">I4sQ", 1, box, struct.unpack(">I", data[at:at + 4])[0] + 8))


def sized(data: bytes, box: bytes, size: int, after: int = 0) -> bytes:
    """``data`` with the first box of type ``box`` from ``after`` on saying it is ``size`` bytes long."""
    return changed(data, data.index(box, after) - 4, struct.pack(">I", size))


UNSAFE = """
import io, json, sys
from pathlib import Path
from PIL import Image
from sizeseekerweb import media_preview
from sizeseekerweb.media_index import MediaIndexManager
from sizeseekerweb.media_sources import SourceRegistry
from tests.test_media_index import index_folder

base = Path(sys.argv[1])
registry = SourceRegistry(base / "data" / "media" / "sources.json", drives=lambda: [], phones=lambda: [])
media = MediaIndexManager(base / "data", registry)
previews = media_preview.PreviewManager(media, tools=media_preview.Tools(), auto=False)
source = index_folder(media, base / "pics")
seen = {}
for path in sorted((base / "pics").iterdir()):
    item, data, outcome = previews._item(source, path.name), path.read_bytes(), {}
    for kind in ("thumb", "view", "full"):
        try:
            getattr(previews, kind)(source, path.name)
            outcome[kind] = "made"
        except media_preview.NoPreviewError as exc:
            outcome[kind] = exc.reason
        outcome[kind + " remembered"] = previews.cache.failure(item.key(kind))
    try:
        media_preview.render_image(io.BytesIO(data), media_preview.VIEW_SIZE, io.BytesIO())  # as from a phone
        outcome["bytes"] = "made"
    except media_preview._Failed as exc:
        outcome["bytes"] = str(exc)
    try:
        Image.open(io.BytesIO(data)).load()
        outcome["Image.open"] = "read"
    except OSError as exc:
        outcome["Image.open"] = type(exc).__name__
    seen[path.name] = outcome
print(json.dumps(seen))
"""


def test_a_heic_with_names_pi_heif_cannot_take_never_ends_the_app(tmp_path):
    """In a process of its own, so that a way left open ends only that one: the tile, the large view, the picture
    for zooming in, the bytes from a phone and Image.open itself."""
    put(tmp_path / "pics" / "item type.heic", exif_type(b"E\x8aif"))
    put(tmp_path / "pics" / "content type.heic", as_mime_item(b"application/rdf+xml\x8a"))
    put(tmp_path / "pics" / "version 0.heic", as_version_0(b"\0a/\x8a\0"))
    put(tmp_path / "pics" / "good.heic", HEIC)
    out = subprocess.run([sys.executable, "-c", UNSAFE, str(tmp_path)], cwd=ROOT, capture_output=True, text=True,
                         timeout=120, env=dict(os.environ, SIZESEEKERWEB_DATA=str(tmp_path / "appdata")))
    assert out.returncode == 0, (f"{out.returncode:#x}", out.stderr[-3000:])
    refused = {"thumb": REFUSED, "thumb remembered": REFUSED, "view": REFUSED, "view remembered": REFUSED,
               "full": REFUSED, "full remembered": None, "bytes": REFUSED, "Image.open": "UnsafeHeifError"}
    made = {"thumb": "made", "thumb remembered": None, "view": "made", "view remembered": None,
            "full": "made", "full remembered": None, "bytes": "made", "Image.open": "read"}
    assert json.loads(out.stdout.splitlines()[-1]) == {
        "item type.heic": refused, "content type.heic": refused, "version 0.heic": refused, "good.heic": made}


@pytest.mark.parametrize("data", [
    exif_type(b"Ex\0\x8a"), exif_type(b"E\xc3\xa9f"),  # UTF-8 up to the first NUL, as PyUnicode_FromString reads it
    as_mime_item(b"application/rdf+xml"), as_mime_item(b"text/\xc3\xa9"), as_version_0(b"\0a/b\0"),
    of_64_bits(HEIC, b"mdat"), with_header(HEIC, b"mdat", b"\0\0\0\0mdat"), of_64_bits(HEIC, b"meta"),
], ids=["NUL", "two bytes", "mime", "mime UTF-8", "version 0", "64 bits", "to the end", "meta of 64 bits"])
def test_what_pi_heif_can_take_is_shown(data):
    out = io.BytesIO()
    render_image(io.BytesIO(data), THUMB_SIZE, out)
    assert corners(image_of(out.getvalue())) == UPRIGHT


def test_a_meta_box_of_64_bits_is_read_too():
    from sizeseekerweb.heif_check import UnsafeHeifError, check

    data = io.BytesIO(of_64_bits(exif_type(b"E\x8aif"), b"meta"))
    data.seek(7)
    with pytest.raises(UnsafeHeifError, match="item type"):
        check(data)
    assert data.tell() == 0
    data = io.BytesIO(of_64_bits(HEIC, b"meta"))
    check(data)
    assert data.tell() == 0


@pytest.mark.parametrize("data", [
    HEIC[:HEIC.index(b"iinf") + 30],
    sized(HEIC, b"iinf", 1000),
    sized(HEIC, b"infe", 25, after=exif_type_at() - 16),
    sized(HEIC, b"infe", 18, after=exif_type_at() - 16),
    sized(HEIC, b"iref", 7),
    changed(HEIC, exif_type_at() - 8, b"\x04"),
    as_version_0(b"\0text"),
], ids=["file ends in iinf", "iinf longer than meta", "infe longer than iinf", "infe ends in its type",
        "box shorter than its header", "infe of version 4", "content type without its end"])
def test_a_heic_whose_boxes_cannot_be_read_cleanly_is_refused(data):
    """Rather no picture than one from boxes that might hide such a name: pi-heif does not see them."""
    with pytest.raises(_Failed) as caught:
        render_image(io.BytesIO(data), THUMB_SIZE, io.BytesIO())
    assert str(caught.value) == REFUSED


def short_picture() -> bytes:
    """iloc gives the picture half its length: the decoder (libde265) runs out of data, an EOFError of pi-heif."""
    at = HEIC.index(b"iloc") + 4 + 8 + 10 + 4  # the first item: ID, reference, base offset, count, offset, length
    return changed(HEIC, at, struct.pack(">I", struct.unpack(">I", HEIC[at:at + 4])[0] // 2))


def too_large() -> bytes:
    """ispe says 320 x 240, the picture is 640 x 480: libheif's own limit, a RuntimeError of pi-heif."""
    at = HEIC.index(b"ispe") + 8  # after version and flags
    return changed(HEIC, at, struct.pack(">II", 320, 240))


def test_a_heic_the_decoder_gives_up_on_is_unreadable_and_remembered(media, tmp_path, monkeypatch):
    put(tmp_path / "pics" / "short.heic", short_picture())
    put(tmp_path / "pics" / "large.heic", too_large())
    previews = previews_for(media)
    source = index_folder(media, tmp_path / "pics")
    for name in ("short.heic", "large.heic"):
        for kind in ("thumb", "view"):
            with pytest.raises(NoPreviewError) as caught:
                getattr(previews, kind)(source, name)
            assert caught.value.reason == "unreadable: OSError", (name, kind)  # as for a broken JPEG
            assert previews.cache.failure(previews._item(source, name).key(kind)) == caught.value.reason
        with pytest.raises(NoPreviewError):
            previews.full(source, name)
        with pytest.raises(_Failed):
            render_image(io.BytesIO((tmp_path / "pics" / name).read_bytes()), VIEW_SIZE, io.BytesIO())
    calls = []
    monkeypatch.setattr(media_preview, "render_image", lambda *a, **k: calls.append(a))
    for name in ("short.heic", "large.heic"):
        for kind in ("thumb", "view"):
            with pytest.raises(NoPreviewError):
                getattr(previews, kind)(source, name)
    assert calls == [] and previews.missing(source) == 0


def test_the_api_has_no_preview_for_them(client, tmp_path):
    client.app.state.media.previews.auto = False
    put(tmp_path / "pics" / "short.heic", short_picture())
    put(tmp_path / "pics" / "large.heic", too_large())
    source_id = add_and_index(client, tmp_path / "pics")
    for name in ("short.heic", "large.heic"):
        for url in ("/api/media/thumb", "/api/media/view"):
            r = client.get(url, params={"source": source_id, "path": name})
            assert r.status_code == 404 and r.json()["detail"]["code"] == "no_preview", (name, url)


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
