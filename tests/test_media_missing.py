"""A file that is not there any more is not a file that changed: the gallery says ``file_missing`` instead
of ``index_outdated``, for local files and for files on a phone, in every way it asks for one (tile, large
view, original, stills, playing, the Windows player). A drive or a phone that is gone as a whole stays
"not connected". Only with files in tmp_path and fake phones; nothing is ever opened."""

import os
import re

import pytest
from fastapi.testclient import TestClient

from sizeseekerweb import media_preview
from sizeseekerweb.app import create_app

from .conftest import BASE_URL, PORT, WRITE_HEADERS
from .test_layout_ui import function, js
from .test_media_api import add_and_index
from .test_media_phone import CAMERA, GOPRO
from .test_media_play import Player, VideoPhone
from .test_media_preview import FAKE_TOOLS, FakeRunner, gallery, jpeg_bytes, previews_for, put  # noqa: F401
from .test_ui_texts import I18N_JS, MEDIA_JS, error_texts, texts

MISSING, OUTDATED = (409, "file_missing"), (409, "index_outdated")
PICTURE, MOVIE = "DCIM/Camera/20250131_142205.jpg", "DCIM/Camera/20240101_080000.mp4"
ON_PHONE, GX, CLIP = f"{CAMERA}/red.jpg", f"{GOPRO}/GX010007.MP4", f"{CAMERA}/blue.mp4"
LOCAL_WAYS = ("thumb", "view", "full", "frames", "GET play", "video", "POST open")
TEXTS = {"de": "Die Datei ist nicht mehr da. Bitte die Quelle neu indexieren.",
         "en": "The file is no longer there. Please re-index the source."}
OLD_TEXTS = {"de": "Die Datei hat sich seit dem Indexieren geändert. Bitte die Quelle neu indexieren.",
             "en": "The file changed since indexing. Please re-index the source."}


@pytest.fixture(autouse=True)
def opened(monkeypatch):
    """What would have been opened in Windows: never anything here."""
    calls = []
    monkeypatch.setattr(os, "startfile", lambda *args, **kwargs: calls.append(args), raising=False)
    return calls


def reply(r) -> tuple:
    """Status and error code of an answer (None if it is no error)."""
    if r.headers.get("content-type") != "application/json":
        return r.status_code, None
    return r.status_code, r.json().get("detail", {}).get("code")


# ---------------------------------------------------------------- local files
@pytest.fixture
def local(manager, index, settings, scan_roots, media, gallery, monkeypatch):  # noqa: F811
    """(client, source id, folder) of the indexed gallery, with a fake ffmpeg for the stills.

    The list of sources is not looked at again by itself during a test: what was connected stays
    so until a test says otherwise, as in the seconds after a drive was unplugged.
    """
    monkeypatch.setattr(media_preview, "SOURCES_TTL", 3600.0)
    previews_for(media, FAKE_TOOLS, FakeRunner())  # instead of the one without ffmpeg
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots, media), base_url=BASE_URL)
    source = add_and_index(client, gallery)
    assert media.previews._connected(source) is not None  # remembered as connected from now on
    return client, source, gallery


def local_answers(client, source) -> dict:
    """Every way the gallery asks for a local picture or video."""
    def get(name, path):
        return reply(client.get(f"/api/media/{name}", params={"source": source, "path": path}))

    return {
        "thumb": get("thumb", PICTURE), "view": get("view", PICTURE), "full": get("full", PICTURE),
        "frames": get("frames", MOVIE), "GET play": get("play", MOVIE), "video": get("video", MOVIE),
        "POST open": reply(client.post("/api/media/open", json={"source": source, "path": MOVIE}, headers=WRITE_HEADERS)),
    }


def test_a_deleted_local_file_is_missing_not_changed(local, opened):
    client, source, folder = local
    os.remove(folder / PICTURE)  # inside tmp_path
    os.remove(folder / MOVIE)
    assert local_answers(client, source) == dict.fromkeys(LOCAL_WAYS, MISSING)
    assert opened == []


@pytest.mark.parametrize("change", [
    lambda path: put(path, path.read_bytes() + b"x"),
    lambda path: os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 60)),
])
def test_a_changed_local_file_is_still_outdated(local, opened, change):
    client, source, folder = local
    change(folder / PICTURE)
    change(folder / MOVIE)
    assert local_answers(client, source) == dict.fromkeys(LOCAL_WAYS, OUTDATED)
    assert opened == []


def test_a_drive_that_is_gone_is_not_connected_rather_than_a_missing_file(local, opened):
    client, source, folder = local
    os.rename(folder, folder.with_name("unplugged"))  # inside tmp_path
    gone = {"thumb": (404, "not_cached"), "view": (404, "not_cached"), "full": (409, "source_disconnected"),
            "frames": (404, "not_cached"),
            **dict.fromkeys(("GET play", "video", "POST open"), (409, "source_disconnected"))}
    assert local_answers(client, source) == gone  # just now: the list of sources does not know it yet
    client.app.state.media.previews._sources = (-1e9, {})
    assert local_answers(client, source) == gone  # and once it does
    assert opened == []


# ---------------------------------------------------------------- files on a phone
@pytest.fixture
def s(tmp_path, manager, index, settings, scan_roots):
    setup = Player(tmp_path, VideoPhone())
    setup.client = TestClient(create_app(PORT, manager, index, settings, scan_roots, setup.media), base_url=BASE_URL)
    yield setup
    setup.previews.cancel_frames_job()
    setup.previews.wait()


def phone_answers(s) -> dict:
    """Every way the gallery asks for a picture or a video of a phone; of a transfer it started: how it ended."""
    def get(name, path):
        return reply(s.client.get(f"/api/media/{name}", params={"source": s.phone.id, "path": path}))

    answers = {"thumb": get("thumb", ON_PHONE), "view": get("view", ON_PHONE), "full": get("full", ON_PHONE),
               "frames": get("frames", GX)}  # its LRV would be transferred: the phone is asked for that
    for name in ("frames", "play"):  # the stills of a video, and watching it
        r = s.client.post(f"/api/media/{name}", json={"source": s.phone.id, "path": CLIP}, headers=WRITE_HEADERS)
        if r.status_code != 202:
            answers[f"POST {name}"] = reply(r)
            continue
        assert name == "frames" or r.json()["ready"] is False
        s.previews.wait()
        job = s.client.get("/api/media/frames/job").json()["job"]
        assert job["path"] == CLIP
        answers[f"POST {name}"] = (job["state"], job["error"])
    return answers


def test_a_file_deleted_on_the_phone_is_missing_not_changed(s):
    for name in ("red", "gopro", "blue"):
        del s.phone.files[name]
    s.phone.update()
    assert phone_answers(s) == {**dict.fromkeys(("thumb", "view", "full", "frames"), MISSING),
                                "POST frames": ("error", "file_missing"), "POST play": ("error", "file_missing")}
    assert s.reads() == [] and s.files() == []


def test_a_file_changed_on_the_phone_is_still_outdated(s):
    s.phone.files["red"] = (CAMERA, "red.jpg", jpeg_bytes((800, 800)), jpeg_bytes())
    s.phone.files["gopro"] = (GOPRO, "GX010007.MP4", b"other", None)
    s.phone.files["blue"] = (CAMERA, "blue.mp4", b"other", None)
    s.phone.update()
    assert phone_answers(s) == {**dict.fromkeys(("thumb", "view", "full", "frames"), OUTDATED),
                                "POST frames": ("error", "index_outdated"), "POST play": ("error", "index_outdated")}
    assert s.reads() == [] and s.files() == []


def test_a_phone_that_is_gone_is_not_connected_rather_than_a_missing_file(s):
    s.unplug()
    assert phone_answers(s) == {"thumb": (404, "not_cached"), "view": (404, "not_cached"),
                                "full": (409, "source_disconnected"), "frames": (404, "not_cached"),
                                "POST frames": (409, "source_disconnected"), "POST play": (409, "source_disconnected")}
    assert s.files() == []


def test_a_phone_that_cannot_be_opened_any_more_is_no_missing_file(s, monkeypatch):
    def unplugged():
        raise OSError("the device is not connected")  # pulled out just now: still in the list of sources

    monkeypatch.setattr(s.phone, "open", unplugged)
    assert phone_answers(s) == {**dict.fromkeys(("thumb", "view", "full"), (503, "device_error")),
                                "frames": (200, None),  # offers the video itself, the LRV could not be looked for
                                "POST frames": ("error", "device_error"), "POST play": ("error", "device_error")}
    assert s.files() == []


# ---------------------------------------------------------------- what the page says
def test_the_page_has_a_text_of_its_own_for_a_missing_file():
    assert error_texts()["file_missing"] == "mFileMissing" and error_texts()["index_outdated"] == "mIndexOutdated"
    assert texts("mFileMissing") == [TEXTS["de"], TEXTS["en"]]
    assert texts("mIndexOutdated") == [OLD_TEXTS["de"], OLD_TEXTS["en"]]


def test_errors_and_ended_transfers_say_it_in_both_languages():
    table = re.search(r"^const ERROR_TEXTS = \{.*?^\};$", MEDIA_JS, re.DOTALL | re.MULTILINE).group(0)
    seen = js(f"""
        globalThis.document = {{ documentElement: {{}} }}; // for setLang
        {I18N_JS}
        {table}
        {function("errorText")}
        {function("runError")}
        const said = {{}};
        for (const lang of ["de", "en"]) {{
          setLang(lang);
          said[lang] = [
            errorText({{ code: "file_missing", message: "raw" }}), runError("file_missing"),
            t("mVideoFailed", {{ message: runError("file_missing") }}),
            errorText({{ code: "index_outdated", message: "raw" }}), runError("index_outdated"),
          ];
        }}
        done(said);""")
    for lang in ("de", "en"):
        missing, job, video, changed, changed_job = seen[lang]
        assert missing == job == TEXTS[lang] and video.endswith(f": {TEXTS[lang]}")
        assert changed == changed_job == OLD_TEXTS[lang]
