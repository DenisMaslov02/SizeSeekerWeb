import os
import threading

import pytest
from fastapi.testclient import TestClient

from sizeseekerweb.app import create_app
from sizeseekerweb.media_index import MediaIndexManager
from sizeseekerweb.media_preview import PreviewManager, Tools

from .conftest import BASE_URL, PORT, WRITE_HEADERS, stop_previews
from .test_media_index import PHONE_LISTINGS, FakeMtpSource, media_tree, phone_registry, sized_folders  # noqa: F401
from .test_media_preview import (  # noqa: F401
    FAKE_TOOLS,
    LRV,
    VIDEO,
    FakePhone,
    FakeRunner,
    Locked,
    gallery,
    image_of,
    phone_listings,
    put,
    wait_for_run,
)

TRAVERSAL = ["..", "..\\", "..\\..\\Windows", "../..", "DCIM/../../x", "DCIM\\..\\..", "C:\\Windows", "C:/",
             "/etc/passwd", "\\\\server\\share", "\\Windows", "DCIM/Camera/../../../x.jpg"]
PREVIEW_GETS = ("/api/media/thumb", "/api/media/view", "/api/media/frames", "/api/media/frame")
PHOTO_PATH = "DCIM/Camera/20250131_142205.jpg"
VIDEO_PATH = "DCIM/Camera/20240101_080000.mp4"


def add_and_index(client, path) -> str:
    r = client.post("/api/media/sources", json={"path": str(path)}, headers=WRITE_HEADERS)
    assert r.status_code == 201, r.text
    source_id = r.json()["id"]
    r = client.post("/api/media/index", json={"source": source_id}, headers=WRITE_HEADERS)
    assert r.status_code == 202, r.text
    client.app.state.media.wait()
    assert client.get("/api/media/index").json()["build"]["state"] == "done"
    return source_id


@pytest.fixture
def phone_client(tmp_path, manager, index, settings, scan_roots):
    gate = threading.Event()
    gate.set()
    phone = FakeMtpSource(PHONE_LISTINGS, gate=gate)
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
    PreviewManager(media, tools=Tools())
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots, media), base_url=BASE_URL)
    client.phone = phone
    yield client
    stop_previews(media)


# ---------------------------------------------------------------- security
def test_media_write_requests_need_the_custom_header(client, media_tree):
    assert client.post("/api/media/sources", json={"path": str(media_tree)}).status_code == 403
    assert client.get("/api/media/sources").json() == []
    assert client.post("/api/media/index", json={"source": "vol-deadbeef"}).status_code == 403
    assert client.delete("/api/media/index").status_code == 403
    assert client.delete("/api/media/sources/dir-0123456789abcdef").status_code == 403


def test_media_index_start_without_header_does_not_run(phone_client):
    phone = phone_client.phone
    assert phone_client.post("/api/media/index", json={"source": phone.id}).status_code == 403
    assert phone_client.get("/api/media/index").json() == {"build": None}


def test_media_delete_source_without_header_keeps_it(client, media_tree):
    source_id = add_and_index(client, media_tree)
    assert client.delete(f"/api/media/sources/{source_id}").status_code == 403
    assert [s["id"] for s in client.get("/api/media/sources").json()] == [source_id]


def test_media_write_requests_from_a_foreign_origin_are_rejected(client, media_tree):
    headers = {**WRITE_HEADERS, "Origin": "https://evil.example"}
    assert client.post("/api/media/sources", json={"path": str(media_tree)}, headers=headers).status_code == 403
    assert client.post("/api/media/index", json={"source": "vol-deadbeef"}, headers=headers).status_code == 403


def test_pictures_and_videos_cannot_be_embedded_by_other_sites(client, gallery):
    # Any web page could show them with <img> or <video> (no Origin on such a GET) and so test what is indexed.
    source_id = add_and_index(client, gallery)
    photo, video = {"source": source_id, "path": PHOTO_PATH}, {"source": source_id, "path": VIDEO_PATH}
    answers = [client.get("/api/media/thumb", params=photo), client.get("/api/media/view", params=photo),
               client.get("/api/media/full", params=photo),
               client.get("/api/media/video", params=video, headers={"Range": "bytes=0-3"}),
               client.get("/api/media/thumb", params={"source": source_id, "path": "DCIM/Camera/none.jpg"})]
    answers.append(client.get("/api/media/thumb", params=photo, headers={"If-None-Match": answers[0].headers["etag"]}))
    assert [r.status_code for r in answers] == [200, 200, 200, 206, 404, 304]
    assert answers[3].content == b"zzzz"
    for r in answers:
        assert r.headers["cross-origin-resource-policy"] == "same-origin", r.url


# ---------------------------------------------------------------- sources
def test_add_folder_source(client, media_tree):
    r = client.post("/api/media/sources", json={"path": str(media_tree)}, headers=WRITE_HEADERS)
    assert r.status_code == 201
    source = r.json()
    assert source["id"].startswith("dir-") and source["kind"] == "folder" and source["type"] == "local"
    assert source["connected"] is True and source["added"] is True and source["index"] is None
    listed = client.get("/api/media/sources").json()
    # The free space of the real disk may change between the two requests.
    assert [{**s, "free": None} for s in listed] == [{**source, "indexing": False, "free": None}]


def test_add_source_checks_the_path(client, tree):
    for path, status in (("relative\\path", 400), ("", 400), (str(tree / "missing"), 404),
                         (str(tree / "a.txt"), 404)):
        r = client.post("/api/media/sources", json={"path": path}, headers=WRITE_HEADERS)
        assert r.status_code == status, path
    assert client.get("/api/media/sources").json() == []


def test_remove_source(client, media_tree):
    source_id = add_and_index(client, media_tree)
    r = client.delete(f"/api/media/sources/{source_id}", headers=WRITE_HEADERS)
    assert r.status_code == 200 and r.json() == {"removed": True}
    assert client.get("/api/media/sources").json() == []
    assert (media_tree / "DCIM" / "100GOPRO" / "GX010141.MP4").exists()
    r = client.delete(f"/api/media/sources/{source_id}", headers=WRITE_HEADERS)
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found"
    assert client.delete("/api/media/sources/..%5C..%5Cx", headers=WRITE_HEADERS).status_code == 404


def test_phones_cannot_be_removed(phone_client):
    r = phone_client.delete(f"/api/media/sources/{phone_client.phone.id}", headers=WRITE_HEADERS)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "not_removable"


# ---------------------------------------------------------------- index
def test_index_api(client, media_tree):
    assert client.get("/api/media/index").json() == {"build": None}
    source_id = add_and_index(client, media_tree)
    build = client.get("/api/media/index").json()["build"]
    assert build["source"] == source_id and build["files"] == 7 and build["errors"] == 0
    [listed] = client.get("/api/media/sources").json()
    assert listed["index"]["files"] == 7 and listed["indexing"] is False
    assert client.delete("/api/media/index", headers=WRITE_HEADERS).json() == {"cancelled": False}


def test_index_unknown_source(client):
    r = client.post("/api/media/index", json={"source": "vol-deadbeef"}, headers=WRITE_HEADERS)
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found"
    assert client.post("/api/media/index", json={"source": "C:\\"}, headers=WRITE_HEADERS).status_code == 404
    assert client.post("/api/media/index", json={}, headers=WRITE_HEADERS).status_code == 422


def test_index_busy_and_cancel(phone_client):
    phone = phone_client.phone
    phone.gate.clear()
    r = phone_client.post("/api/media/index", json={"source": phone.id}, headers=WRITE_HEADERS)
    assert r.status_code == 202 and r.json()["build"]["source"] == phone.id
    try:
        assert phone.walking.wait(5)
        r = phone_client.post("/api/media/index", json={"source": phone.id}, headers=WRITE_HEADERS)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "media_index_running"
        assert phone_client.delete("/api/media/index", headers=WRITE_HEADERS).json() == {"cancelled": True}
    finally:
        phone.gate.set()
        phone_client.app.state.media.wait()
    assert phone_client.get("/api/media/index").json()["build"]["state"] == "cancelled"


def test_fake_phone_via_api(phone_client):
    phone = phone_client.phone
    assert phone_client.post("/api/media/index", json={"source": phone.id}, headers=WRITE_HEADERS).status_code == 202
    phone_client.app.state.media.wait()
    data = phone_client.get("/api/media/folder", params={"source": phone.id, "path": "Internal storage/DCIM"}).json()
    assert [f["name"] for f in data["folders"]] == ["Camera", "GoPro"]
    assert data["parent"] == "Internal storage"
    gopro = phone_client.get("/api/media/folder",
                             params={"source": phone.id, "path": "Internal storage/DCIM/GoPro"}).json()
    assert [(f["name"], f["thm"], f["lrv"]) for f in gopro["files"]] == [("GX010007.MP4", "GX010007.THM", "GL010007.LRV")]
    assert "object_id" not in gopro["files"][0]


# ---------------------------------------------------------------- folder
def test_folder_api(client, media_tree):
    source_id = add_and_index(client, media_tree)
    data = client.get("/api/media/folder", params={"source": source_id, "path": "DCIM/100GOPRO"}).json()
    assert data["scheme"] == "gopro" and data["sort"] == "auto" and data["chapters_split"] is False
    assert [f["name"] for f in data["files"]] == ["GX010141.MP4", "GX020141.MP4", "GX010142.MP4"]
    assert data["files"][0]["date_unreliable"] is False
    by_name = client.get("/api/media/folder", params={"source": source_id, "path": "DCIM/100GOPRO", "sort": "name"})
    assert by_name.json()["chapters_split"] is True and by_name.json()["sort"] == "name"
    root = client.get("/api/media/folder", params={"source": source_id}).json()
    assert root["path"] == "" and [f["name"] for f in root["folders"]] == ["DCIM"]


def test_folder_api_sorts_by_date_both_ways(client, media_tree):
    folder = media_tree / "DCIM" / "100GOPRO"
    for day, name in enumerate(("GX010142.MP4", "GX010141.MP4", "GX020141.MP4"), 1):
        os.utime(folder / name, (1_750_000_000 + day * 86400,) * 2)
    source_id = add_and_index(client, media_tree)

    def listed(sort):
        params = {"source": source_id, "path": "DCIM/100GOPRO", "sort": sort}
        data = client.get("/api/media/folder", params=params).json()
        assert data["sort"] == data["order"] == sort
        return [f["name"] for f in data["files"]]

    assert listed("oldest") == ["GX010142.MP4", "GX010141.MP4", "GX020141.MP4"]
    assert listed("newest") == ["GX010141.MP4", "GX020141.MP4", "GX010142.MP4"]  # chapters stay in order
    assert client.get("/api/media/folder", params={"source": source_id, "sort": "date"}).status_code == 422


def test_folder_api_lists_folders_by_size_when_sorted_by_size(client, tmp_path):
    source_id = add_and_index(client, sized_folders(tmp_path / "sized"))

    def folders(sort):
        return [f["name"] for f in client.get("/api/media/folder", params={"source": source_id, "sort": sort}).json()["folders"]]

    assert folders("size") == ["a", "D", "b", "C"]
    assert folders("auto") == ["a", "b", "C", "D"]


def test_folder_api_errors(client, media_tree):
    source = client.post("/api/media/sources", json={"path": str(media_tree)}, headers=WRITE_HEADERS).json()
    r = client.get("/api/media/folder", params={"source": source["id"]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_indexed"
    source_id = add_and_index(client, media_tree)
    r = client.get("/api/media/folder", params={"source": source_id, "path": "Docs"})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found"
    r = client.get("/api/media/folder", params={"source": "dir-0123456789abcdef"})
    assert r.status_code == 404
    assert client.get("/api/media/folder", params={"source": source_id, "sort": "evil"}).status_code == 422
    assert client.get("/api/media/folder", params={"path": "DCIM"}).status_code == 422


@pytest.mark.parametrize("path", ["..", "..\\", "..\\..\\Windows", "../..", "DCIM/../../x", "DCIM\\..\\..",
                                  "C:\\Windows", "C:/", "/etc/passwd", "\\\\server\\share", "\\Windows"])
def test_folder_api_rejects_path_traversal(client, media_tree, path):
    source_id = add_and_index(client, media_tree)
    r = client.get("/api/media/folder", params={"source": source_id, "path": path})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "invalid_path"


def test_folder_api_rejects_source_traversal(client, media_tree):
    add_and_index(client, media_tree)
    for source in ("..", "..\\..\\x", "dir-0123456789abcdef/../..", "C:\\"):
        r = client.get("/api/media/folder", params={"source": source})
        assert r.status_code == 404, source


# ---------------------------------------------------------------- previews
@pytest.fixture
def preview_phone(tmp_path, manager, index, settings, scan_roots):
    phone = FakePhone(phone_listings())
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
    PreviewManager(media, tools=FAKE_TOOLS, runner=FakeRunner(duration=30.0), auto=False)
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots, media), base_url=BASE_URL)
    client.phone = phone
    r = client.post("/api/media/index", json={"source": phone.id}, headers=WRITE_HEADERS)
    assert r.status_code == 202
    media.wait()
    yield client
    stop_previews(media)


def test_app_creates_the_preview_manager(tmp_path, manager, index, settings, scan_roots, media_registry):
    media = MediaIndexManager(tmp_path / "other", media_registry)
    assert media.previews is None and media.on_indexed is None
    create_app(PORT, manager, index, settings, scan_roots, media)
    assert isinstance(media.previews, PreviewManager) and media.on_indexed == media.previews._indexed


def test_preview_write_requests_need_the_custom_header(client, gallery):
    source_id = add_and_index(client, gallery)
    previews = client.app.state.media.previews
    wait_for_run(previews)
    assert client.get("/api/media/thumb", params={"source": source_id, "path": PHOTO_PATH}).status_code == 200
    cached = sorted(p.name for p in previews.cache.folder.iterdir())
    run = previews.status()["run"]
    requests = (
        ("POST", "/api/media/frames", {"source": source_id, "path": VIDEO_PATH}),
        ("DELETE", "/api/media/frames/job", None),
        ("POST", "/api/media/previews", {"source": source_id}),
        ("DELETE", "/api/media/previews", None),
        ("DELETE", "/api/media/cache", None),
    )
    for method, url, body in requests:
        r = client.request(method, url, json=body)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "forbidden_origin", url
        foreign = {**WRITE_HEADERS, "Origin": "https://evil.example"}
        assert client.request(method, url, json=body, headers=foreign).status_code == 403, url
    assert sorted(p.name for p in previews.cache.folder.iterdir()) == cached
    assert previews.status()["run"] == run and previews.job is None


@pytest.mark.parametrize("path", TRAVERSAL)
def test_preview_endpoints_reject_path_traversal(client, gallery, path):
    source_id = add_and_index(client, gallery)
    for url in PREVIEW_GETS:
        r = client.get(url, params={"source": source_id, "path": path, "i": 0})
        assert r.status_code == 400 and r.json()["detail"]["code"] == "invalid_path", url
    r = client.post("/api/media/frames", json={"source": source_id, "path": path}, headers=WRITE_HEADERS)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "invalid_path"


def test_preview_endpoints_only_serve_indexed_files(client, gallery):
    source_id = add_and_index(client, gallery)
    put(gallery / "DCIM" / "Camera" / "new.jpg", gallery.joinpath(PHOTO_PATH).read_bytes())  # not indexed
    for path in ("DCIM/100GOPRO/GX010141.THM", "DCIM/Camera/new.jpg", "DCIM/Camera/missing.jpg", "DCIM",
                 "DCIM/Camera"):
        for url in PREVIEW_GETS:
            r = client.get(url, params={"source": source_id, "path": path, "i": 0})
            assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found", (url, path)
    for source in ("dir-0123456789abcdef", "..", "C:\\", "dir-0123456789abcdef/../.."):
        for url in PREVIEW_GETS:
            r = client.get(url, params={"source": source, "path": PHOTO_PATH, "i": 0})
            assert r.status_code == 404, (url, source)
    for url in PREVIEW_GETS:
        assert client.get(url, params={"source": source_id}).status_code == 422
        assert client.get(url, params={"source": source_id, "path": ""}).status_code == 422


def test_thumb_and_view_api(client, gallery):
    source_id = add_and_index(client, gallery)
    r = client.get("/api/media/thumb", params={"source": source_id, "path": PHOTO_PATH})
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert image_of(r.content).size == (240, 320)
    assert r.headers["cache-control"] == "private, no-cache" and r.headers["etag"]
    again = client.get("/api/media/thumb", params={"source": source_id, "path": PHOTO_PATH},
                       headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304 and again.content == b""
    r = client.get("/api/media/thumb", params={"source": source_id, "path": "DCIM/Camera/20250131_142206.heic"})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "no_preview"
    r = client.get("/api/media/thumb", params={"source": source_id, "path": VIDEO_PATH})
    assert r.status_code == 503 and r.json()["detail"]["code"] == "ffmpeg_missing"
    r = client.get("/api/media/view", params={"source": source_id, "path": PHOTO_PATH})
    assert r.status_code == 200 and image_of(r.content).size == (300, 400)
    r = client.get("/api/media/view", params={"source": source_id, "path": VIDEO_PATH})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "wrong_kind"
    r = client.get("/api/media/frames", params={"source": source_id, "path": VIDEO_PATH})
    assert r.status_code == 503 and r.json()["detail"]["code"] == "ffmpeg_missing"
    r = client.get("/api/media/frame", params={"source": source_id, "path": VIDEO_PATH, "i": 0})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_cached"
    for i in (-1, 6, "x"):
        r = client.get("/api/media/frame", params={"source": source_id, "path": VIDEO_PATH, "i": i})
        assert r.status_code == 422


def test_locked_cache_files_are_a_temporary_error(client, gallery, monkeypatch):
    previews = client.app.state.media.previews
    previews.auto = False
    source_id = add_and_index(client, gallery)
    Locked(monkeypatch, previews, "replace")
    for url in ("/api/media/thumb", "/api/media/view"):
        r = client.get(url, params={"source": source_id, "path": PHOTO_PATH})
        assert r.status_code == 503 and r.json()["detail"]["code"] == "cache_locked", url


def test_folder_api_has_thumb_and_duration(client, gallery):
    source_id = add_and_index(client, gallery)
    wait_for_run(client.app.state.media.previews)
    files = client.get("/api/media/folder", params={"source": source_id, "path": "DCIM/Camera"}).json()["files"]
    assert {f["name"]: (f["thumb"], f["duration"]) for f in files} == {
        "20240101_080000.mp4": (False, None), "20250131_142205.jpg": (True, None),
        "20250131_142206.heic": (False, None)}


def test_previews_status_start_cancel_and_clear(client, gallery):
    source_id = add_and_index(client, gallery)
    wait_for_run(client.app.state.media.previews)
    status = client.get("/api/media/previews").json()
    assert status["ffmpeg"] is False and status["ffmpeg_version"] is None and status["job"] is None
    assert status["run"]["state"] == "done" and status["run"]["total"] == 5 and status["cache"]["bytes"] > 0
    r = client.post("/api/media/previews", json={"source": source_id}, headers=WRITE_HEADERS)
    assert r.status_code == 202 and r.json()["run"]["source"] == source_id
    client.app.state.media.previews.wait()
    assert client.delete("/api/media/previews", headers=WRITE_HEADERS).json() == {"cancelled": False}
    r = client.delete("/api/media/cache", headers=WRITE_HEADERS)
    assert r.status_code == 200 and r.json() == {"cleared": True, "cache": {"bytes": 0, "files": 0}}
    assert (gallery / PHOTO_PATH).exists()
    assert client.get("/api/media/folder", params={"source": source_id}).status_code == 200
    r = client.post("/api/media/previews", json={"source": "vol-deadbeef"}, headers=WRITE_HEADERS)
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found"


def test_mtp_stills_via_api(preview_phone):
    client, phone = preview_phone, preview_phone.phone
    video = "Phone/DCIM/GoPro/GX010007.MP4"
    info = client.get("/api/media/frames", params={"source": phone.id, "path": video}).json()
    assert info["needs_transfer"] is True and info["size"] == len(LRV) and info["frames"] == []
    assert info["estimated_seconds"] is not None
    assert client.post("/api/media/frames", json={"source": phone.id, "path": video}).status_code == 403
    assert client.get("/api/media/frames/job").json() == {"job": None}
    r = client.post("/api/media/frames", json={"source": phone.id, "path": video}, headers=WRITE_HEADERS)
    assert r.status_code == 202 and r.json()["total"] == len(LRV)
    client.app.state.media.previews.wait()
    assert client.get("/api/media/frames/job").json()["job"]["state"] == "done"
    info = client.get("/api/media/frames", params={"source": phone.id, "path": video}).json()
    assert info["available"] is True and info["duration"] == 30.0 and len(info["frames"]) == 6
    for url in info["frames"]:
        r = client.get(url)
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert client.delete("/api/media/frames/job", headers=WRITE_HEADERS).json() == {"cancelled": False}
    photo = "Phone/DCIM/Camera/20250131_142205.jpg"
    r = client.post("/api/media/frames", json={"source": phone.id, "path": photo}, headers=WRITE_HEADERS)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "wrong_kind"
    camera = client.get("/api/media/frames", params={"source": phone.id, "path": "Phone/DCIM/Camera/20240101_080000.mp4"})
    assert camera.json()["size"] == len(VIDEO)
