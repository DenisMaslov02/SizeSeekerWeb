"""Photos of 200 megapixels (E7): the large view and the picture for zooming in are made. Pillow's limit
against decompression bombs is raised for JPEGs only and only while one is opened, never switched off.
A JPEG just short of twice FULL_SIZE is read at half its scale (zoom_box). Everything else is made as before."""

import io
import struct
import time
import zlib

import pytest
from PIL import Image, ImageOps

from sizeseekerweb import media_preview
from sizeseekerweb.media_preview import (
    FULL_SIZE,
    JPEG_QUALITY,
    LARGEST_PICTURE,
    THUMB_SIZE,
    VIEW_SIZE,
    _Failed,
    _rgb_profile,
    open_picture,
    render_image,
    zoom_box,
)

from .test_media_phone import CAMERA, Phone, Setup
from .test_media_preview import image_of, jpeg_bytes

pytestmark = pytest.mark.filterwarnings("ignore::PIL.Image.DecompressionBombWarning")  # Pillow warns above 102.5 MP

WIDE, HIGH = 16320, 12240  # a Samsung Galaxy S25 Ultra in its 200-MP mode
LIMIT = Image.MAX_IMAGE_PIXELS  # Pillow's own, about 89.5 MP: it fails above twice that
BOMB = "unreadable: DecompressionBombError"
PROFILE = bytes(16) + b"RGB " + bytes(108)


def header_only(width: int, height: int, form="JPEG") -> bytes:
    """A small picture whose header says ``width`` x ``height``: Pillow takes the size from there."""
    if form == "PNG":
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(bytes(99))) + chunk(b"IEND", b""))
    data = bytearray(jpeg_bytes((16, 16)))
    sof = data.index(b"\xff\xc0")
    assert struct.unpack(">HH", data[sof + 5:sof + 9]) == (16, 16)
    data[sof + 5:sof + 9] = struct.pack(">HH", height, width)
    return bytes(data)


def render(source, size, **options) -> Image.Image:
    out = io.BytesIO()
    render_image(source, size, out, **options)
    return image_of(out.getvalue())


def failure(source, size, **options) -> str:
    with pytest.raises(_Failed) as caught:
        render_image(source, size, io.BytesIO(), **options)
    return str(caught.value)


@pytest.fixture(scope="module")
def huge(tmp_path_factory):
    """16320 x 12240, its left quarter red, the rest blue: as it was taken, and lying on its side."""
    folder = tmp_path_factory.mktemp("huge")
    img = Image.new("RGB", (WIDE, HIGH), (0, 0, 255))
    img.paste((255, 0, 0), (0, 0, WIDE // 4, HIGH))
    exif = Image.Exif()
    exif[0x0112] = 6  # has to be turned by 90 degrees: the left becomes the top
    img.save(folder / "straight.jpg", "JPEG", quality=85, icc_profile=PROFILE)
    img.save(folder / "turned.jpg", "JPEG", quality=85, icc_profile=PROFILE, exif=exif)
    return folder


class LargePhone(Phone):
    def __init__(self, pictures: dict):
        self.pictures = pictures
        super().__init__()

    def update(self):
        for name, data in self.pictures.items():
            self.files.setdefault(name, (CAMERA, f"{name}.jpg", data, None))
        super().update()


# ---------------------------------------------------------------- 200 MP
def test_a_200_megapixel_photo_of_a_phone_is_seen_and_zoomed_into(tmp_path, huge):
    s = Setup(tmp_path, LargePhone({name: (huge / f"{name}.jpg").read_bytes() for name in ("straight", "turned")}))
    try:
        for name, upright in (("straight", (WIDE, HIGH)), ("turned", (HIGH, WIDE))):
            path = f"{CAMERA}/{name}.jpg"
            started = time.perf_counter()
            view = image_of(s.view(path)[1])
            assert view.size == tuple(side * VIEW_SIZE // WIDE for side in upright), name
            _key, media_type, data = s.previews.full(s.phone.id, path)
            full = image_of(data)
            assert (media_type, full.size) == ("image/jpeg", (upright[0] // 2, upright[1] // 2)), name  # 8160 long
            assert full.info["icc_profile"] == view.info["icc_profile"] == PROFILE
            top_left, bottom_right = full.getpixel((50, 50)), full.getpixel((full.width - 50, full.height - 50))
            assert top_left[0] > 200 > top_left[2] and bottom_right[2] > 200 > bottom_right[0], name  # upright
            assert Image.MAX_IMAGE_PIXELS == LIMIT
            print(f"{name}: large view and picture for zooming in in {time.perf_counter() - started:.1f} s")
    finally:
        s.previews.wait()


def test_the_large_view_of_200_megapixels_is_made_as_ever(huge, monkeypatch):
    """Only it failed before: with the limit switched off for the old way, it gives the same bytes."""
    for name in ("straight.jpg", "turned.jpg"):
        made = io.BytesIO()
        render_image(huge / name, VIEW_SIZE, made, keep_profile=True)
        with monkeypatch.context() as m:
            m.setattr(Image, "MAX_IMAGE_PIXELS", None)
            assert made.getvalue() == before_e7(huge / name, VIEW_SIZE, keep_profile=True), name
    assert Image.MAX_IMAGE_PIXELS == LIMIT


@pytest.mark.parametrize("size, zoom", [(THUMB_SIZE, False), (VIEW_SIZE, False), (FULL_SIZE, True)])
def test_above_the_raised_limit_it_stays_a_decompression_bomb(size, zoom):
    largest = header_only(16400, 12500)  # 205,000,000 pixels: the data it lacks are grey
    assert LARGEST_PICTURE == 16400 * 12500
    assert max(render(io.BytesIO(largest), size, zoom=zoom).size) == size
    assert failure(io.BytesIO(header_only(16400, 12501)), size, zoom=zoom) == BOMB
    assert failure(io.BytesIO(header_only(14000, 14000, "PNG")), size, zoom=zoom) == BOMB  # read whole: as ever
    assert failure(io.BytesIO(header_only(13000, 13000, "PNG")), size, zoom=zoom) != BOMB  # below Pillow's own
    assert failure(io.BytesIO(b"no picture at all"), size, zoom=zoom) == "unsupported_format"
    assert Image.MAX_IMAGE_PIXELS == LIMIT  # also after every failure


def test_the_limit_is_raised_only_while_a_picture_is_opened_and_only_by_one(monkeypatch):
    seen, real = [], Image.open

    def watched(*args, **kwargs):
        seen.append((Image.MAX_IMAGE_PIXELS, media_preview._PIXELS_LOCK.locked()))
        return real(*args, **kwargs)

    monkeypatch.setattr(Image, "open", watched)
    with open_picture(io.BytesIO(jpeg_bytes())) as img:
        assert Image.MAX_IMAGE_PIXELS == LIMIT and not media_preview._PIXELS_LOCK.locked()
        img.load()
    assert seen == [(LARGEST_PICTURE // 2, True)]


# ---------------------------------------------------------------- the scale of the picture for zooming in
@pytest.mark.parametrize("size, read", [
    ((16320, 12240), (8160, 6120)),    # 200 MP: half, a little smaller than FULL_SIZE
    ((12240, 16320), (6120, 8160)),    # the same, taken upright
    ((16383, 12287), (8192, 6144)),
    ((15447, 11585), (7724, 5793)),    # 4:3 just above Pillow's own limit: half as well
    ((15402, 11552), (7701, 5776)),    # half the longer side is 94 % of FULL_SIZE
    ((15400, 11550), (15400, 11550)),  # less: read whole, as ever
    ((16384, 12288), (8192, 6144)),    # twice FULL_SIZE: (FULL_SIZE, FULL_SIZE) would read it whole
    ((20000, 10000), (10000, 5000)),   # a panorama: the same
    ((40000, 5000), (10000, 1250)),
    ((9000, 6750), (9000, 6750)),      # as ever
    ((4000, 3000), (4000, 3000)),
    ((64, 48), (64, 48)),
])
def test_a_jpeg_for_zooming_in_is_read_at_the_smallest_scale_that_fills_it(size, read):
    with open_picture(io.BytesIO(header_only(*size))) as img:
        img.draft("RGB", zoom_box(*img.size, FULL_SIZE))
        assert img.size == read
        assert max(read) >= FULL_SIZE or 2 * max(read) >= max(size)  # at most halved below FULL_SIZE


# ---------------------------------------------------------------- everything else as before
def before_e7(source, size, keep_profile=False) -> bytes:
    """render_image as it was before E7, written out here on purpose (without its error codes)."""
    output = io.BytesIO()
    with Image.open(source) as img:
        profile = _rgb_profile(img) if keep_profile else None
        img.draft("RGB", (size, size))
        img = ImageOps.exif_transpose(img)
        img.thumbnail((size, size))
        if img.mode in ("RGBA", "LA", "P", "PA"):
            img = img.convert("RGBA")
            flat = Image.new("RGB", img.size, (255, 255, 255))
            flat.paste(img, mask=img.getchannel("A"))
            img = flat
        elif img.mode != "RGB":
            img = img.convert("RGB")
        img.save(output, "JPEG", quality=JPEG_QUALITY, optimize=True, icc_profile=profile)
    return output.getvalue()


def normal_pictures() -> dict:
    grad = Image.linear_gradient("L")
    pictures = {}
    for name, size, form, options in [
        ("small", (64, 48), "JPEG", {}), ("phone", (4000, 3000), "JPEG", {"icc_profile": PROFILE}),
        ("turned", (3000, 4000), "JPEG", {"orientation": 6}), ("larger", (FULL_SIZE + 400, 6300), "JPEG", {}),
        ("grey", (900, 600), "JPEG", {"mode": "L"}), ("clear", (900, 600), "PNG", {"mode": "RGBA"}),
    ]:
        g = grad.resize(size)
        img = Image.merge("RGB", (g, g.transpose(Image.Transpose.FLIP_LEFT_RIGHT), Image.new("L", size, 70)))
        img = img.convert(options.pop("mode", "RGB"))
        exif = Image.Exif()
        if options.pop("orientation", None):
            exif[0x0112] = 6
        out = io.BytesIO()
        img.save(out, form, **({"exif": exif} if form == "JPEG" else {}), **options)
        pictures[name] = out.getvalue()
    return pictures


def test_other_pictures_are_made_as_before_byte_for_byte():
    for name, data in normal_pictures().items():
        for size, keep, zoom in [(THUMB_SIZE, False, False), (VIEW_SIZE, True, False), (FULL_SIZE, True, True)]:
            made = io.BytesIO()
            render_image(io.BytesIO(data), size, made, keep_profile=keep, zoom=zoom)
            assert made.getvalue() == before_e7(io.BytesIO(data), size, keep_profile=keep), (name, size)
    assert Image.MAX_IMAGE_PIXELS == LIMIT


def test_only_the_picture_for_zooming_in_is_read_at_another_scale(tmp_path, monkeypatch):
    s, calls, real = Setup(tmp_path, Phone()), [], render_image
    monkeypatch.setattr(media_preview, "render_image", lambda source, size, out, **options: calls.append(
        (size, options)) or real(source, size, out, **options))
    path = f"{CAMERA}/red.jpg"
    try:
        s.thumb(path)
        s.view(path)
        s.previews.full(s.phone.id, path)
    finally:
        s.previews.wait()
    assert calls == [(THUMB_SIZE, {}), (VIEW_SIZE, {"keep_profile": True}),
                     (FULL_SIZE, {"keep_profile": True, "zoom": True})]
