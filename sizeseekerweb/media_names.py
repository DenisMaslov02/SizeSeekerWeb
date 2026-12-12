"""Media file names: kinds, camera naming schemes, sorting, groups.

Pure functions only - nothing here touches the file system or a device.

Schemes (case does not matter, only the stem before the extension counts)
    gopro    new cameras: ``G[HXS]`` + 2 digits chapter + 4 digits recording
             (``GX010141`` = recording 141, chapter 1);
             old cameras: ``GOPR0141`` = chapter 1, ``GP010141`` = chapter 2,
             ``GP020141`` = chapter 3.
    samsung  ``YYYYMMDD_HHMMSS`` anywhere in the name (``20250131_142205_01``)
             gives the capture time: exactly 8 + 6 digits, not part of a
             longer digit run (voice memos ``Sprache YYMMDD_HHMMSS`` do not
             match); impossible dates give nothing.
    iphone   ``IMG_####`` (also ``IMG_E####`` and ``Img ####`` as renamed on
             import); no date in the name.

GoPro side files are no media of their own but belong to a video:
``GL010141.LRV`` (low-res copy, new cameras) belongs to ``GX010141`` or
``GH010141``; ``<stem>.THM`` (thumbnail) and old ``GOPR0141.LRV`` /
``GP010141.LRV`` belong to the video with the same stem.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from datetime import datetime

MEDIA_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif", ".dng"})
MEDIA_VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v", ".3gp", ".mkv", ".avi", ".webm"})
SIDECAR_EXTENSIONS = frozenset({".thm", ".lrv"})

SORT_MODES = ("auto", "name", "oldest", "newest", "size")
MIN_RELIABLE_YEAR = 2005
FUTURE_TOLERANCE = 24 * 3600  # time zones, slightly fast camera clocks
ORDER_TOLERANCE = 60  # seconds a later recording may look older (FAT: 2 s steps)
GOPRO_NEW_NAMES_SINCE = datetime(2017, 9, 1)  # GH/GX/GS names exist since the HERO6
GOPRO_NEW_FAMILIES = frozenset({"GH", "GX", "GS"})

_GOPRO_NEW = re.compile(r"^G([HXS])(\d{2})(\d{4})$", re.IGNORECASE)
_GOPRO_OLD_FIRST = re.compile(r"^GOPR(\d{4})$", re.IGNORECASE)
_GOPRO_OLD_NEXT = re.compile(r"^GP(\d{2})(\d{4})$", re.IGNORECASE)
_GOPRO_LRV_NEW = re.compile(r"^GL(\d{6})$", re.IGNORECASE)
_SAMSUNG = re.compile(r"(?<!\d)(\d{8})_(\d{6})(?!\d)")
_IPHONE = re.compile(r"^IMG[_ ]E?(\d{4})(?!\d)", re.IGNORECASE)
_NATURAL = re.compile(r"(\d+)")


def split_ext(name: str) -> tuple[str, str]:
    """``("GX010141", ".mp4")`` - extension lowercased, stem unchanged."""
    dot = name.rfind(".")
    if dot <= 0:
        return name, ""
    return name[:dot], name[dot:].lower()


def media_kind(name: str) -> str | None:
    """"image", "video" or None (not a media file, side files included)."""
    ext = split_ext(name)[1]
    if ext in MEDIA_IMAGE_EXTENSIONS:
        return "image"
    if ext in MEDIA_VIDEO_EXTENSIONS:
        return "video"
    return None


@dataclass(frozen=True)
class NameInfo:
    scheme: str | None = None      # "gopro" | "samsung" | "iphone" | None
    recording: int | None = None   # GoPro recording number
    chapter: int | None = None     # GoPro chapter, 1 = first file of a recording
    family: str | None = None      # GoPro prefix of the recording: "GH", "GX", "GS" or "GOPR"
    taken: datetime | None = None  # capture time from the name (local time, naive)

    @property
    def group(self) -> str | None:
        """Key shared by all chapters of one GoPro recording, e.g. ``GX0141``."""
        if self.scheme != "gopro":
            return None
        return f"{self.family}{self.recording:04d}"


def parse_name(name: str) -> NameInfo:
    stem = split_ext(name)[0]
    m = _GOPRO_NEW.match(stem)
    if m:
        return NameInfo("gopro", int(m.group(3)), int(m.group(2)), "G" + m.group(1).upper())
    m = _GOPRO_OLD_FIRST.match(stem)
    if m:
        return NameInfo("gopro", int(m.group(1)), 1, "GOPR")
    m = _GOPRO_OLD_NEXT.match(stem)
    if m:
        return NameInfo("gopro", int(m.group(2)), int(m.group(1)) + 1, "GOPR")
    m = _SAMSUNG.search(stem)
    if m:
        try:
            taken = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
        except ValueError:
            taken = None
        if taken is not None:
            return NameInfo("samsung", taken=taken)
    if _IPHONE.match(stem):
        return NameInfo("iphone")
    return NameInfo()


# ---------------------------------------------------------------- side files
@dataclass(frozen=True)
class Sidecar:
    kind: str                # "thm" | "lrv"
    stems: tuple[str, ...]   # possible video stems, uppercased, best first


def sidecar_info(name: str) -> Sidecar | None:
    """Which video a GoPro side file belongs to, None if it is no side file."""
    stem, ext = split_ext(name)
    if ext not in SIDECAR_EXTENSIONS:
        return None
    kind = ext[1:]
    stem = stem.upper()
    m = _GOPRO_LRV_NEW.match(stem)
    if kind == "lrv" and m:
        digits = m.group(1)
        return Sidecar(kind, (f"GX{digits}", f"GH{digits}", f"GS{digits}"))
    return Sidecar(kind, (stem,))


def match_sidecars(names) -> dict[str, dict[str, str]]:
    """Side files of one folder per video: ``{video: {"thm": name, "lrv": name}}``.

    Only videos get side files; side files without their video are dropped.
    """
    videos: dict[str, str] = {}
    for name in names:
        if media_kind(name) == "video":
            videos.setdefault(split_ext(name)[0].upper(), name)
    found: dict[str, dict[str, str]] = {}
    for name in sorted(names, key=natural_key):
        side = sidecar_info(name)
        if side is None:
            continue
        for stem in side.stems:
            video = videos.get(stem)
            if video is not None:
                found.setdefault(video, {}).setdefault(side.kind, name)
                break
    return found


# ---------------------------------------------------------------- schemes
def detect_scheme(names) -> str | None:
    """Scheme of more than half of the media files, otherwise None."""
    counts: dict[str | None, int] = {}
    total = 0
    for name in names:
        if media_kind(name) is None:
            continue
        total += 1
        scheme = parse_name(name).scheme
        counts[scheme] = counts.get(scheme, 0) + 1
    for scheme, count in counts.items():
        if scheme is not None and count * 2 > total:
            return scheme
    return None


def natural_key(name: str) -> list:
    """Case-insensitive, numbers by value: ``IMG_2`` before ``IMG_10``."""
    parts = _NATURAL.split(name.casefold())
    return [int(p) if i % 2 else p for i, p in enumerate(parts)]


# ---------------------------------------------------------------- sorting
def sort_entries(entries, mode: str = "auto") -> dict:
    """Sort the media files of one folder.

    ``entries`` are dicts with at least ``name``, ``size`` and ``mtime`` (file
    date, epoch seconds or None). Returns::

        {"entries": [...],          # copies with scheme/recording/chapter/taken/group/part/parts
         "scheme": "gopro" | ...,   # detected for the folder (None if none)
         "mode": "auto" | ...,      # the requested mode
         "order": "gopro" | "samsung" | "name" | "oldest" | "newest" | "size",  # what was used
         "chapters_split": bool,    # chapters of one GoPro recording no longer adjacent
         "groups": [...]}           # GoPro recordings: key, recording, parts, size, names

    Modes: auto (GoPro: recording, then chapter; Samsung: capture time; else
    name), name (natural, case-insensitive), oldest and newest (first, by file
    date; files without a date come last in both), size (largest first). Ties
    are broken by name. Newest takes a GoPro recording as one: it stands where its
    latest chapter belongs, with its chapters in their order.
    """
    if mode not in SORT_MODES:
        raise ValueError(f"unknown sort mode: {mode}")
    items = [_annotate(e) for e in entries]
    scheme = detect_scheme(e["name"] for e in items)
    order = mode
    if mode == "auto":
        order = scheme if scheme in ("gopro", "samsung") else "name"

    if order == "gopro":
        def key(e):
            if e["scheme"] == "gopro":
                return (0, e["recording"], e["group"] or "", e["chapter"], natural_key(e["name"]))
            return (1, 0, "", 0, natural_key(e["name"]))
    elif order == "samsung":
        def key(e):
            if e["taken"] is not None:
                return (0, e["taken"], natural_key(e["name"]))
            return (1, "", natural_key(e["name"]))
    elif order == "oldest":
        def key(e):
            mtime = e.get("mtime")
            return (mtime is None, mtime or 0, natural_key(e["name"]))
    elif order == "newest":
        recordings: dict[str, tuple] = {}  # group -> what all its chapters are sorted by
        for group, chapters in _by_group(items).items():
            dates = [e["mtime"] for e in chapters if e.get("mtime") is not None]
            recordings[group] = (not dates, -max(dates, default=0), natural_key(chapters[0]["name"]), group)

        def key(e):
            if e["group"]:
                return (*recordings[e["group"]], e["chapter"], natural_key(e["name"]))
            mtime = e.get("mtime")
            return (mtime is None, -(mtime or 0), natural_key(e["name"]), "", 0, [])
    elif order == "size":
        def key(e):
            return (-(e.get("size") or 0), natural_key(e["name"]))
    else:
        def key(e):
            return natural_key(e["name"])

    items.sort(key=key)
    groups = _groups(items)
    return {
        "entries": items,
        "scheme": scheme,
        "mode": mode,
        "order": order,
        "chapters_split": _chapters_split(items, groups),
        "groups": list(groups.values()),
    }


def _annotate(entry: dict) -> dict:
    info = parse_name(entry["name"])
    item = dict(entry)
    item.update(
        scheme=info.scheme,
        recording=info.recording,
        chapter=info.chapter,
        taken=info.taken.isoformat() if info.taken else None,
        group=None,
        part=None,
        parts=None,
    )
    if info.scheme == "gopro" and media_kind(entry["name"]) == "video":
        item["group"] = info.group
    return item


def _by_group(items: list[dict]) -> dict[str, list[dict]]:
    """The videos of every GoPro recording in chapter order."""
    members: dict[str, list[dict]] = {}
    for e in items:
        if e["group"]:
            members.setdefault(e["group"], []).append(e)
    return {key: sorted(chapters, key=lambda e: (e["chapter"], natural_key(e["name"])))
            for key, chapters in members.items()}


def _groups(items: list[dict]) -> dict[str, dict]:
    """GoPro recordings (videos only); sets part/parts on the entries."""
    groups = {}
    for key, ordered in _by_group(items).items():
        for n, e in enumerate(ordered, 1):
            e["part"], e["parts"] = n, len(ordered)
        groups[key] = {
            "key": key,
            "recording": ordered[0]["recording"],
            "parts": len(ordered),
            "size": sum(e.get("size") or 0 for e in ordered),
            "names": [e["name"] for e in ordered],
        }
    return groups


def _chapters_split(items: list[dict], groups: dict[str, dict]) -> bool:
    """True if a recording with several chapters is not shown as one run in chapter order."""
    position = {id(e): i for i, e in enumerate(items)}
    by_group: dict[str, list[dict]] = {}
    for e in items:
        if e["group"] and groups[e["group"]]["parts"] > 1:
            by_group.setdefault(e["group"], []).append(e)
    for chapters in by_group.values():
        places = [position[id(e)] for e in chapters]  # already in list order
        if places[-1] - places[0] != len(places) - 1:
            return True
        parts = [e["part"] for e in chapters]
        if parts != sorted(parts):
            return True
    return False


# ---------------------------------------------------------------- dates
def date_unreliable(entries, scheme: str | None = None, now: float | None = None) -> list[bool]:
    """Which file dates should not be trusted, one flag per entry (same order).

    A date (``mtime``, epoch seconds) is marked unreliable when

    1. it lies more than a day in the future, or
    2. its year is before 2005 (cameras with an empty clock battery start at
       1970, 1980 or similar), or
    3. the file has a new GoPro name (``GH``/``GX``/``GS``, whatever the
       folder's scheme) and a date before 2017-09-01 (local time): that naming
       only exists since the HERO6 (autumn 2017), so such a date is a reset
       camera clock (seen: a whole folder dated January 2016), or
    4. ``scheme`` is "gopro" and the date runs backwards against the recording
       numbers: going through the GoPro files by recording, then chapter, a
       file is marked when it is more than 60 s older than the newest trusted
       date of an earlier recording/chapter. That is what a camera whose clock
       was reset produces. Only the files after the jump are marked, earlier
       files keep their date (dates already marked by 1.-3. do not count).

    Conservative by design: files without a date are never marked, folders of
    other schemes only get rules 1-3, old GoPro names (``GOPR``/``GP``) get
    no date floor beyond rule 2, a folder that is consistently dated early in
    a year is not suspicious by itself, and a wrap of the GoPro counter
    (9999 -> 0001) is not detected and may mark the files before the wrap.
    """
    now = time.time() if now is None else now
    flags = []
    for e in entries:
        mtime = e.get("mtime")
        bad = False
        if mtime is not None:
            if not math.isfinite(mtime) or mtime > now + FUTURE_TOLERANCE:
                bad = True
            else:
                try:
                    bad = datetime.fromtimestamp(mtime).year < MIN_RELIABLE_YEAR
                except (OverflowError, OSError, ValueError):
                    bad = True
            if not bad and mtime < GOPRO_NEW_NAMES_SINCE.timestamp():
                info = parse_name(e["name"])
                bad = info.scheme == "gopro" and info.family in GOPRO_NEW_FAMILIES
        flags.append(bad)

    if scheme == "gopro":
        gopro = []
        for i, e in enumerate(entries):
            info = parse_name(e["name"])
            if info.scheme == "gopro" and e.get("mtime") is not None and not flags[i]:
                gopro.append((info.recording, info.chapter, i))
        gopro.sort()
        newest = None
        for _rec, _chapter, i in gopro:
            mtime = entries[i]["mtime"]
            if newest is not None and mtime < newest - ORDER_TOLERANCE:
                flags[i] = True
            else:
                newest = mtime if newest is None else max(newest, mtime)
    return flags
