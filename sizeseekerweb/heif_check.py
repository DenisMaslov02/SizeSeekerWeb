"""Which HEIC/HEIF files pi-heif may open, and pi-heif's class for Pillow that asks before it opens one.

pi-heif 1.4.0, the newest there is, is built from the C code of pillow-heif 1.4.0. Opening a file, it makes Python
strings of the type and the content type of every metadata item of a picture (PyUnicode_FromString) and puts them
into a dict without looking at them. A name that is no UTF-8 (the item type "Exif" with one byte changed to 0x8a is
enough) gives NULL there, and the whole process ends with an access violation, which no except catches. The app
ended again at every start, when it went on making the tiles. pillow-heif fixed it in 1.8.0, but comes with x265,
which is GPL.

So the boxes of a file are read here first (ISO/IEC 14496-12 and 23008-12): every 'infe' box in every 'iinf' of
every 'meta' box at the top of the file. The file is refused (UnsafeHeifError, an OSError like that of a broken
picture) if an item type up to its first NUL, or a content type, is no UTF-8 by the strict rule PyUnicode_FromString
follows (in version 0 and 1 of an 'infe' box: any of its strings), and also if its boxes cannot be read cleanly:
rather no picture than an ended app. Only reads; the data (mdat) is skipped, not read.
"""

from __future__ import annotations

import os
import struct

from pi_heif import HeifImageFile
from PIL import Image


class UnsafeHeifError(OSError):
    """A HEIC/HEIF that pi-heif does not get, see above."""


class CheckedHeifImageFile(HeifImageFile):
    """pi-heif's HEIF for Pillow, which checks the file first, and for a picture the decoder gives up on raises an
    OSError, as Pillow's own formats do for a broken picture."""

    def _open(self):
        check(self.fp)
        super()._open()

    def load(self):
        try:
            return super().load()
        except (EOFError, RuntimeError) as exc:  # what pi-heif makes of an error of libheif or libde265
            if type(exc) not in (EOFError, RuntimeError):  # RecursionError and the like: an error of a program
                raise
            raise OSError(f"HEIF not decoded: {type(exc).__name__}: {exc}") from exc


def register() -> None:
    """CheckedHeifImageFile in the place of pi-heif's class, after pi_heif.register_heif_opener: every Image.open
    in the app goes through it."""
    accept = Image.OPEN[HeifImageFile.format][1]
    Image.register_open(HeifImageFile.format, CheckedHeifImageFile, accept)


def check(fp) -> None:
    """UnsafeHeifError unless pi-heif may open the file object ``fp``. It is read from the start, and is at the
    start again afterwards."""
    try:
        fp.seek(0, os.SEEK_END)
        end = fp.tell()
        for kind, start, stop in _boxes(lambda at, count: _read(fp, at, count), 0, end):
            if kind == b"meta":
                content = _read(fp, start, stop - start)
                if len(content) != stop - start:
                    raise UnsafeHeifError("meta box cut off")
                _meta(content)
    finally:
        fp.seek(0)


def _read(fp, at: int, count: int) -> bytes:
    fp.seek(at)
    return fp.read(count)


def _boxes(read, start: int, end: int):
    """(type, start of the content, end) of each box from ``start`` to ``end``, which they have to fill exactly.
    ``read(at, count)`` gives the bytes. Size 1: the size follows the type, in 64 bits; size 0: up to ``end``."""
    at = start
    while at < end:
        header = read(at, min(16, end - at))
        if len(header) < 8:
            raise UnsafeHeifError(f"box at {at} cut off")
        size, kind = struct.unpack(">I4s", header[:8])
        content = at + 8
        if size == 1:
            if len(header) < 16:
                raise UnsafeHeifError(f"box at {at} cut off")
            size, content = struct.unpack(">Q", header[8:16])[0], at + 16
        elif size == 0:
            size = end - at
        if not content - at <= size <= end - at:
            raise UnsafeHeifError(f"box {kind!r} at {at} of {size} bytes does not fit")
        yield kind, content, at + size
        at += size


def _meta(meta: bytes) -> None:
    """The content of a 'meta' box: version and flags, then boxes."""
    if len(meta) < 4:
        raise UnsafeHeifError("meta box cut off")
    for kind, start, stop in _boxes(_reader(meta), 4, len(meta)):
        if kind == b"iinf":
            _iinf(meta[start:stop])


def _iinf(iinf: bytes) -> None:
    """Version and flags, the number of items (16 bits in version 0, else 32), then their 'infe' boxes."""
    first = 4 + (2 if iinf[:1] == b"\0" else 4)
    if len(iinf) < first:
        raise UnsafeHeifError("iinf box cut off")
    for kind, start, stop in _boxes(_reader(iinf), first, len(iinf)):
        if kind == b"infe":
            _infe(iinf[start:stop])


def _infe(infe: bytes) -> None:
    """One item. Version 0 and 1: item ID, protection index, name, content type, content encoding. From version 2:
    item ID (16 bits in version 2, else 32), protection index, type, name, and for a 'mime' item the content type."""
    version = infe[0] if infe else None
    if version in (0, 1):
        for string in _strings(infe, 8, 3):
            _utf8(string, "string of an item")
    elif version in (2, 3):
        at = 4 + (2 if version == 2 else 4) + 2
        kind = infe[at:at + 4]
        if len(kind) < 4:
            raise UnsafeHeifError("infe box cut off")
        _utf8(kind.split(b"\0")[0], "item type")
        if kind == b"mime":
            _utf8(_strings(infe, at + 4, 2)[1], "content type")
    else:
        raise UnsafeHeifError(f"infe box of version {version}")


def _strings(data: bytes, at: int, count: int) -> list[bytes]:
    """``count`` strings from ``at`` on, each up to its NUL. Those the box ends before are empty (so libheif reads
    them); one without its NUL is an error."""
    if at > len(data):
        raise UnsafeHeifError("box cut off")
    strings = []
    for _ in range(count):
        if at == len(data):
            strings.append(b"")
            continue
        nul = data.find(b"\0", at)
        if nul < 0:
            raise UnsafeHeifError("string without its end")
        strings.append(data[at:nul])
        at = nul + 1
    return strings


def _utf8(raw: bytes, what: str) -> None:
    try:
        raw.decode("utf-8")  # strict, as PyUnicode_FromString
    except UnicodeDecodeError:
        raise UnsafeHeifError(f"{what} {raw[:40]!r} is no UTF-8") from None


def _reader(data: bytes):
    return lambda at, count: data[at:at + count]
