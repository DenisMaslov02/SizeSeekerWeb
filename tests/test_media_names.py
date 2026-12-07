import itertools
from datetime import datetime

import pytest

from sizeseekerweb.media_names import (
    MEDIA_IMAGE_EXTENSIONS,
    MEDIA_VIDEO_EXTENSIONS,
    date_unreliable,
    detect_scheme,
    match_sidecars,
    media_kind,
    natural_key,
    parse_name,
    sidecar_info,
    sort_entries,
)

NOW = datetime(2026, 6, 1, 12, 0, 0).timestamp()


def ts(*args) -> float:
    return datetime(*args).timestamp()


# ---------------------------------------------------------------- kinds
def test_required_extensions_are_listed():
    assert {".jpg", ".jpeg", ".png", ".heic", ".webp", ".gif"} <= MEDIA_IMAGE_EXTENSIONS
    assert {".mp4", ".mov", ".m4v", ".3gp", ".mkv", ".avi"} <= MEDIA_VIDEO_EXTENSIONS


@pytest.mark.parametrize("name,kind", [
    ("a.jpg", "image"), ("A.JPEG", "image"), ("x.HeIc", "image"), ("p.webp", "image"), ("g.GIF", "image"),
    ("v.MP4", "video"), ("v.mov", "video"), ("v.M4V", "video"), ("v.3gp", "video"), ("v.mkv", "video"),
    ("v.avi", "video"),
    ("GL010141.LRV", None), ("GX010141.THM", None), ("notes.txt", None), ("noext", None),
    (".jpg", None), ("archive.jpg.zip", None),
])
def test_media_kind(name, kind):
    assert media_kind(name) == kind


# ---------------------------------------------------------------- parse_name
def test_gopro_new_names():
    info = parse_name("GX010141.MP4")
    assert (info.scheme, info.recording, info.chapter, info.group) == ("gopro", 141, 1, "GX0141")
    info = parse_name("gh030007.mp4")
    assert (info.scheme, info.recording, info.chapter, info.group) == ("gopro", 7, 3, "GH0007")
    assert parse_name("GS010002.360").scheme == "gopro"


def test_gopro_old_names():
    first, second, third = parse_name("GOPR0141.MP4"), parse_name("GP010141.MP4"), parse_name("gp020141.mp4")
    assert (first.recording, first.chapter) == (141, 1)
    assert (second.recording, second.chapter) == (141, 2)
    assert (third.recording, third.chapter) == (141, 3)
    assert first.group == second.group == third.group == "GOPR0141"


@pytest.mark.parametrize("name", ["GX01014.MP4", "GX0101411.MP4", "GA010141.MP4", "GOPR141.MP4", "xGX010141.MP4",
                                  "GOPRO0141.MP4", "GP0101.MP4"])
def test_not_gopro(name):
    assert parse_name(name).scheme != "gopro"


def test_samsung_names():
    info = parse_name("20250131_142205.jpg")
    assert info.scheme == "samsung" and info.taken == datetime(2025, 1, 31, 14, 22, 5)
    assert parse_name("20250131_142205_01.jpg").taken == datetime(2025, 1, 31, 14, 22, 5)
    assert parse_name("VID_20240229_235959.mp4").taken == datetime(2024, 2, 29, 23, 59, 59)
    assert parse_name("20250131_142205.JPG").recording is None


@pytest.mark.parametrize("name", ["20251399_120000.jpg", "20250230_120000.jpg", "20250131_250000.jpg",
                                  "20250131_126000.jpg", "120250131_142205.jpg", "20250131_1422051.jpg",
                                  "2025013_142205.jpg"])
def test_samsung_invalid_dates_give_nothing(name):
    info = parse_name(name)
    assert info.taken is None and info.scheme is None


def test_iphone_names():
    for name in ("IMG_0001.HEIC", "img_1234.jpg", "IMG_E1234.JPG", "IMG_1234 (1).jpg"):
        info = parse_name(name)
        assert info.scheme == "iphone" and info.taken is None, name
    assert parse_name("IMG_12345.jpg").scheme is None
    # Android "IMG_<date>_<time>" carries a date
    assert parse_name("IMG_20250131_142205.jpg").scheme == "samsung"


@pytest.mark.parametrize("name", ["Img 0001.mp4", "IMG 1234.MOV", "img 0042.jpg", "iMg_0007.HEIC"])
def test_iphone_names_renamed_on_import(name):
    info = parse_name(name)
    assert info.scheme == "iphone" and info.taken is None


@pytest.mark.parametrize("name", ["Img 12345.mp4", "Img  0001.mp4", "Img-0001.mp4", "Img 123.mp4", "XImg 0001.mp4"])
def test_not_iphone(name):
    assert parse_name(name).scheme is None


def test_iphone_folder_with_mixed_spellings():
    assert detect_scheme(["Img 0001.mp4", "IMG_0002.JPG", "img 0003.MOV", "other.jpg"]) == "iphone"


@pytest.mark.parametrize("name", ["Sprache 250131_142205.m4a", "Sprache 250131_142205.mp4", "250131_142205.jpg",
                                  "1220250131_142205.jpg", "20250131_14220599.jpg", "x20250131_142205123.jpg"])
def test_samsung_needs_exactly_eight_and_six_digits(name):
    info = parse_name(name)
    assert info.scheme is None and info.taken is None


def test_samsung_voice_memos_are_no_media():
    assert media_kind("Sprache 250131_142205.m4a") is None


def test_other_names():
    assert parse_name("holiday.jpg").scheme is None
    assert parse_name("DSC_0001.JPG").scheme is None


# ---------------------------------------------------------------- side files
def test_sidecar_info():
    assert sidecar_info("GL010141.LRV").kind == "lrv"
    assert sidecar_info("GL010141.LRV").stems[:2] == ("GX010141", "GH010141")
    assert sidecar_info("gx010141.thm").stems == ("GX010141",)
    assert sidecar_info("GOPR0141.LRV").stems == ("GOPR0141",)
    assert sidecar_info("GOPR0141.THM").stems == ("GOPR0141",)
    assert sidecar_info("GP010141.LRV").stems == ("GP010141",)
    assert sidecar_info("GX010141.MP4") is None
    assert sidecar_info("readme.txt") is None


def test_match_sidecars_new_and_old_cameras():
    names = ["GX010141.MP4", "GL010141.LRV", "GX010141.THM", "GH010150.MP4", "GL010150.LRV",
             "GOPR0141.MP4", "GOPR0141.THM", "GOPR0141.LRV", "GP010141.MP4", "GP010141.LRV",
             "GL019999.LRV", "orphan.THM", "GOPR0141.JPG"]
    found = match_sidecars(names)
    assert found == {
        "GX010141.MP4": {"lrv": "GL010141.LRV", "thm": "GX010141.THM"},
        "GH010150.MP4": {"lrv": "GL010150.LRV"},
        "GOPR0141.MP4": {"thm": "GOPR0141.THM", "lrv": "GOPR0141.LRV"},
        "GP010141.MP4": {"lrv": "GP010141.LRV"},
    }


def test_match_sidecars_many_recordings():
    # real GoPro folders hold dozens of GX/GL/THM triples
    names = []
    for rec in range(100, 148):
        names += [f"GX01{rec:04d}.MP4", f"GL01{rec:04d}.LRV", f"GX01{rec:04d}.THM"]
    names += ["GX020120.MP4", "GL020120.LRV", "GX020120.THM"]
    found = match_sidecars(names)
    assert len(found) == 49
    assert found["GX010147.MP4"] == {"lrv": "GL010147.LRV", "thm": "GX010147.THM"}
    assert found["GX020120.MP4"] == {"lrv": "GL020120.LRV", "thm": "GX020120.THM"}
    assert found["GX010120.MP4"] == {"lrv": "GL010120.LRV", "thm": "GX010120.THM"}


def test_match_sidecars_is_case_insensitive():
    assert match_sidecars(["gx010141.mp4", "gl010141.lrv"]) == {"gx010141.mp4": {"lrv": "gl010141.lrv"}}


# ---------------------------------------------------------------- detect_scheme
def test_detect_scheme_majority():
    assert detect_scheme(["GX010141.MP4", "GX020141.MP4", "other.jpg"]) == "gopro"
    assert detect_scheme(["20250131_142205.jpg", "20250131_142206.jpg", "x.png"]) == "samsung"
    assert detect_scheme(["IMG_0001.JPG", "IMG_0002.JPG", "IMG_0003.HEIC"]) == "iphone"


def test_detect_scheme_needs_more_than_half():
    assert detect_scheme(["GX010141.MP4", "other.jpg"]) is None  # exactly 50 %
    assert detect_scheme(["GX010141.MP4", "20250131_142205.jpg", "IMG_0001.JPG"]) is None
    assert detect_scheme([]) is None


def test_detect_scheme_ignores_non_media():
    names = ["GX010141.MP4", "GL010141.LRV", "GX010141.THM", "a.txt", "b.txt", "c.txt"]
    assert detect_scheme(names) == "gopro"
    assert detect_scheme(["a.txt", "GOPR0001.THM"]) is None


# ---------------------------------------------------------------- sorting
def entry(name, size=1, mtime=None):
    return {"name": name, "size": size, "mtime": mtime}


GOPRO_FOLDER = [
    entry("GX020141.MP4", 400, ts(2025, 5, 1, 10, 20)),
    entry("GX010142.MP4", 300, ts(2025, 5, 1, 11, 0)),
    entry("GX010141.MP4", 500, ts(2025, 5, 1, 10, 10)),
    entry("GX030141.MP4", 100, ts(2025, 5, 1, 10, 25)),
]


def names(result):
    return [e["name"] for e in result["entries"]]


def test_auto_sorts_gopro_by_recording_then_chapter():
    result = sort_entries(GOPRO_FOLDER, "auto")
    assert names(result) == ["GX010141.MP4", "GX020141.MP4", "GX030141.MP4", "GX010142.MP4"]
    assert result["scheme"] == "gopro" and result["order"] == "gopro" and result["mode"] == "auto"
    assert result["chapters_split"] is False


def test_gopro_groups():
    result = sort_entries(GOPRO_FOLDER, "auto")
    groups = {g["key"]: g for g in result["groups"]}
    assert groups["GX0141"] == {"key": "GX0141", "recording": 141, "parts": 3, "size": 1000,
                                "names": ["GX010141.MP4", "GX020141.MP4", "GX030141.MP4"]}
    assert groups["GX0142"]["parts"] == 1
    first = result["entries"][0]
    assert (first["group"], first["part"], first["parts"], first["chapter"]) == ("GX0141", 1, 3, 1)


def test_old_gopro_names_sort_in_chapter_order():
    folder = [entry("GP020141.MP4"), entry("GOPR0142.MP4"), entry("GP010141.MP4"), entry("GOPR0141.MP4")]
    result = sort_entries(folder, "auto")
    assert names(result) == ["GOPR0141.MP4", "GP010141.MP4", "GP020141.MP4", "GOPR0142.MP4"]
    assert result["chapters_split"] is False
    # by name the chapters of 0141 are torn apart
    by_name = sort_entries(folder, "name")
    assert names(by_name) == ["GOPR0141.MP4", "GOPR0142.MP4", "GP010141.MP4", "GP020141.MP4"]
    assert by_name["chapters_split"] is True


def test_name_sort_warns_when_chapters_split():
    result = sort_entries(GOPRO_FOLDER, "name")
    assert names(result) == ["GX010141.MP4", "GX010142.MP4", "GX020141.MP4", "GX030141.MP4"]
    assert result["chapters_split"] is True


def test_size_sort_largest_first_and_warns():
    result = sort_entries(GOPRO_FOLDER, "size")
    assert names(result) == ["GX010141.MP4", "GX020141.MP4", "GX010142.MP4", "GX030141.MP4"]
    assert result["chapters_split"] is True


def test_date_sort_keeps_chapters_together_when_dates_agree():
    oldest = sort_entries(GOPRO_FOLDER, "oldest")
    assert names(oldest) == ["GX010141.MP4", "GX020141.MP4", "GX030141.MP4", "GX010142.MP4"]
    assert oldest["order"] == "oldest" and oldest["chapters_split"] is False
    # newest first: the recordings, not the chapters of one
    newest = sort_entries(GOPRO_FOLDER, "newest")
    assert names(newest) == ["GX010142.MP4", "GX010141.MP4", "GX020141.MP4", "GX030141.MP4"]
    assert newest["order"] == "newest" and newest["chapters_split"] is False


def test_oldest_first_warns_when_chapters_split():
    # 0142 was started between the chapters of 0141 (a second camera, a changed clock)
    folder = [entry("GX010141.MP4", mtime=100.0), entry("GX010142.MP4", mtime=200.0), entry("GX020141.MP4", mtime=300.0)]
    assert sort_entries(folder, "oldest")["chapters_split"] is True
    # together, but the dates run against the chapters
    against = [entry("GX010141.MP4", mtime=300.0), entry("GX020141.MP4", mtime=200.0)]
    assert sort_entries(against, "oldest")["chapters_split"] is True


@pytest.mark.parametrize("dates", list(itertools.product((None, 100.0, 200.0, 300.0), repeat=3)))
def test_newest_first_never_splits_or_turns_a_recording(dates):
    chapters = ["GX010141.MP4", "GX020141.MP4", "GX030141.MP4"]
    others = [entry("GX010142.MP4", mtime=200.0), entry("GX011141.MP4", mtime=100.0), entry("A.jpg", mtime=300.0),
              entry("GX020141.jpg", mtime=200.0), entry("a.jpg"), entry("z.jpg", mtime=150.0), entry("z.mp4")]
    folder = others[:3] + [entry(n, mtime=d) for n, d in zip(reversed(chapters), dates)] + others[3:]
    result = sort_entries(folder, "newest")
    shown = names(result)
    at = shown.index(chapters[0])
    assert shown[at:at + 3] == chapters and result["chapters_split"] is False
    # the recording stands where its latest known date belongs
    latest = max((d for d in dates if d is not None), default=None)
    units = [latest if e["name"] == chapters[0] else e["mtime"]
             for e in result["entries"] if e["name"] not in chapters[1:]]
    assert units == sorted((d for d in units if d is not None), reverse=True) + [None] * units.count(None)


def test_newest_first_with_dates_of_a_real_folder():
    folder = [entry("GX011040.MP4", mtime=ts(2026, 3, 22, 12, 54)), entry("GX011041.MP4", mtime=ts(2026, 3, 22, 13, 42)),
              entry("GX011042.MP4", mtime=ts(2026, 3, 22, 14, 2)), entry("GX021040.MP4", mtime=ts(2026, 3, 22, 13, 3)),
              entry("GX021041.MP4", mtime=ts(2026, 3, 22, 13, 51)), entry("GX031040.MP4", mtime=ts(2026, 3, 22, 13, 12))]
    assert names(sort_entries(folder, "newest")) == [
        "GX011042.MP4", "GX011041.MP4", "GX021041.MP4", "GX011040.MP4", "GX021040.MP4", "GX031040.MP4"]


def test_date_sort_does_not_warn_when_all_chapters_have_the_same_date():
    folder = [entry("GX020141.MP4", mtime=100.0), entry("GX010141.MP4", mtime=100.0)]
    for mode in ("oldest", "newest"):
        result = sort_entries(folder, mode)
        assert names(result) == ["GX010141.MP4", "GX020141.MP4"] and result["chapters_split"] is False


def test_other_sorts_still_warn_when_chapters_run_backwards():
    folder = [entry("GX010141.MP4", 100), entry("GX020141.MP4", 200)]
    assert sort_entries(folder, "size")["chapters_split"] is True


def test_single_chapter_recordings_never_warn():
    folder = [entry("GX010002.MP4"), entry("GX010001.MP4"), entry("holiday.jpg")]
    assert sort_entries(folder, "size")["chapters_split"] is False


def test_auto_sorts_samsung_by_capture_time():
    folder = [entry("20250131_142205_01.jpg"), entry("20250101_000000.mp4"), entry("20250131_142205.jpg"),
              entry("20241231_235959.jpg"), entry("screenshot.png")]
    result = sort_entries(folder, "auto")
    assert names(result) == ["20241231_235959.jpg", "20250101_000000.mp4", "20250131_142205.jpg",
                             "20250131_142205_01.jpg", "screenshot.png"]
    assert result["scheme"] == "samsung" and result["order"] == "samsung"
    assert result["entries"][0]["taken"] == "2024-12-31T23:59:59"


def test_auto_without_scheme_sorts_naturally_by_name():
    folder = [entry("b10.jpg"), entry("B2.jpg"), entry("a.jpg")]
    result = sort_entries(folder, "auto")
    assert names(result) == ["a.jpg", "B2.jpg", "b10.jpg"]
    assert result["scheme"] is None and result["order"] == "name"


def test_iphone_folder_auto_sorts_by_name():
    folder = [entry("IMG_0010.JPG"), entry("IMG_0002.HEIC"), entry("IMG_0001.JPG")]
    result = sort_entries(folder, "auto")
    assert result["scheme"] == "iphone" and result["order"] == "name"
    assert names(result) == ["IMG_0001.JPG", "IMG_0002.HEIC", "IMG_0010.JPG"]


def test_date_sort_puts_missing_dates_last_and_breaks_ties_by_name():
    folder = [entry("a10.jpg", mtime=None), entry("a2.jpg", mtime=None), entry("b10.jpg", mtime=5.0),
              entry("b2.jpg", mtime=5.0), entry("c.jpg", mtime=1.0), entry("d.jpg", mtime=-5.0)]
    assert names(sort_entries(folder, "oldest")) == ["d.jpg", "c.jpg", "b2.jpg", "b10.jpg", "a2.jpg", "a10.jpg"]
    assert names(sort_entries(folder, "newest")) == ["b2.jpg", "b10.jpg", "c.jpg", "d.jpg", "a2.jpg", "a10.jpg"]


def test_sort_does_not_change_the_input_and_rejects_unknown_modes():
    folder = [entry("b.jpg"), entry("a.jpg")]
    sort_entries(folder, "name")
    assert folder == [entry("b.jpg"), entry("a.jpg")]
    for mode in ("evil", "date"):  # "date" was replaced by oldest and newest
        with pytest.raises(ValueError):
            sort_entries(folder, mode)


def test_natural_key():
    assert sorted(["x10", "X9", "x1"], key=natural_key) == ["x1", "X9", "x10"]


# ---------------------------------------------------------------- unreliable dates
def test_future_and_too_old_dates_are_unreliable():
    folder = [entry("a.jpg", mtime=NOW + 3 * 86400), entry("b.jpg", mtime=ts(2004, 12, 31)),
              entry("c.jpg", mtime=ts(2005, 1, 1, 12)), entry("d.jpg", mtime=NOW + 3600),
              entry("e.jpg", mtime=None), entry("f.jpg", mtime=0.0)]
    assert date_unreliable(folder, None, now=NOW) == [True, True, False, False, False, True]


def test_gopro_clock_reset_marks_the_files_after_the_jump():
    folder = [
        entry("GX010141.MP4", mtime=ts(2025, 5, 1, 10, 0)),
        entry("GX020141.MP4", mtime=ts(2025, 5, 1, 10, 9)),
        entry("GX010142.MP4", mtime=ts(2025, 5, 2, 9, 0)),
        entry("GX010143.MP4", mtime=ts(2016, 1, 1, 0, 5)),   # battery out: clock reset
        entry("GX010144.MP4", mtime=ts(2016, 1, 1, 0, 30)),
        entry("GX010145.MP4", mtime=ts(2025, 5, 9, 8, 0)),   # clock set again
    ]
    assert date_unreliable(folder, "gopro", now=NOW) == [False, False, False, True, True, False]


def test_new_gopro_names_dated_before_the_hero6_are_unreliable():
    # Seen on real data: a whole GX folder dated January 2016 (reset clock), order consistent.
    folder = [entry(f"GX01{rec:04d}.MP4", mtime=1452948617 + rec) for rec in range(900, 917)]
    assert date_unreliable(folder, "gopro", now=NOW) == [True] * 17
    assert date_unreliable(folder, None, now=NOW) == [True] * 17


def test_hero6_date_floor_boundaries_and_other_names():
    folder = [
        entry("GH010001.MP4", mtime=ts(2017, 8, 31, 23, 59)),
        entry("GS010002.360", mtime=ts(2017, 9, 1, 0, 0, 1)),
        entry("GX010003.MP4", mtime=ts(2017, 9, 1, 12)),
        entry("GOPR0004.MP4", mtime=ts(2016, 1, 16)),   # old names existed in 2016
        entry("GP010004.MP4", mtime=ts(2016, 1, 16, 0, 20)),
        entry("GL010001.LRV", mtime=ts(2016, 1, 16)),   # side file, no media
        entry("holiday.jpg", mtime=ts(2016, 1, 16)),
    ]
    assert date_unreliable(folder, None, now=NOW) == [True, False, False, False, False, False, False]


def test_gopro_order_check_ignores_input_order_and_small_differences():
    folder = [
        entry("GX010142.MP4", mtime=ts(2025, 5, 1, 10, 0, 30)),
        entry("GX010141.MP4", mtime=ts(2025, 5, 1, 10, 1, 0)),  # 30 s "later" than 142: tolerated
        entry("GX010140.MP4", mtime=ts(2025, 4, 30)),
    ]
    assert date_unreliable(folder, "gopro", now=NOW) == [False, False, False]


def test_gopro_order_check_only_for_gopro_folders():
    folder = [entry("GX010141.MP4", mtime=ts(2025, 5, 2)), entry("GX010142.MP4", mtime=ts(2025, 5, 1))]
    assert date_unreliable(folder, None, now=NOW) == [False, False]
    assert date_unreliable(folder, "gopro", now=NOW) == [False, True]


def test_gopro_order_check_skips_already_bad_dates():
    # A future date must not make every later recording look wrong.
    folder = [entry("GX010141.MP4", mtime=NOW + 10 * 86400), entry("GX010142.MP4", mtime=ts(2025, 5, 1))]
    assert date_unreliable(folder, "gopro", now=NOW) == [True, False]
