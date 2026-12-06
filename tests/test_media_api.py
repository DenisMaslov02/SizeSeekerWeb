import threading

import pytest
from fastapi.testclient import TestClient

from sizeseekerweb.app import create_app
from sizeseekerweb.media_index import MediaIndexManager

from .conftest import BASE_URL, PORT, WRITE_HEADERS
from .test_media_index import PHONE_LISTINGS, FakeMtpSource, media_tree, phone_registry  # noqa: F401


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
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots, media), base_url=BASE_URL)
    client.phone = phone
    return client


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


# ---------------------------------------------------------------- sources
def test_add_folder_source(client, media_tree):
    r = client.post("/api/media/sources", json={"path": str(media_tree)}, headers=WRITE_HEADERS)
    assert r.status_code == 201
    source = r.json()
    assert source["id"].startswith("dir-") and source["kind"] == "folder" and source["type"] == "local"
    assert source["connected"] is True and source["added"] is True and source["index"] is None
    assert client.get("/api/media/sources").json() == [{**source, "indexing": False}]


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
