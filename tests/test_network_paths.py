"""Network paths are refused before anything looks at them.

No test here may ever contact a network: every function that could is replaced
first (``disk``), and answers "does not exist" should the check be missing.
"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from sizeseekerweb import media_plan, media_sources, system
from sizeseekerweb.media_plan import PlanError, check_target_format

from .conftest import BASE_URL, WRITE_HEADERS, write

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows paths")

HOST = "server.invalid"
NETWORK_PATHS = [
    rf"\\{HOST}\share", f"//{HOST}/share", rf"\/{HOST}\share", rf"/\{HOST}/share", rf"\\{HOST}", rf"\\\{HOST}\share",
    rf"\\{HOST}@SSL\DavWWWRoot\x", rf"\\{HOST}\C$\Windows",
    rf"\\?\UNC\{HOST}\share", rf"\\?\unc\{HOST}\share", rf"//?/UNC/{HOST}/share", rf"\/?\Unc/{HOST}\share",
    rf"\\.\UNC\{HOST}\share", rf"\\.\unc\{HOST}\share", rf"//./UNC/{HOST}/share",
    rf"\??\UNC\{HOST}\share", rf"/??/unc/{HOST}/share",
    rf"\\?\GLOBALROOT\Device\Mup\{HOST}\share", rf"\\.\GLOBALROOT\Device\Mup\{HOST}\share",
    rf"\\?\C:\..\UNC\{HOST}\share",
]
NOT_ON_A_DRIVE = ["\\\\?\\C:\\", "\\\\.\\C:\\", "\\\\.\\PhysicalDrive0", "\\Windows", "/"]

ENDPOINTS = {
    "scan": lambda c, p: c.post("/api/scans", json={"path": p}, headers=WRITE_HEADERS),
    "folder": lambda c, p: c.get("/api/folder", params={"path": p}),
    "largest": lambda c, p: c.get("/api/largest", params={"path": p}),
    "reveal": lambda c, p: c.post("/api/reveal", json={"path": p}, headers=WRITE_HEADERS),
    "add source": lambda c, p: c.post("/api/media/sources", json={"path": p}, headers=WRITE_HEADERS),
    "browse": lambda c, p: c.get("/api/media/browse", params={"path": p}),
    "summary": lambda c, p: c.get("/api/media/browse/summary", params={"path": p}),
    "plan": lambda c, p: c.put("/api/media/plan", headers=WRITE_HEADERS, json={"entries": [{
        "source": "vol-deadbeef", "path": "a.jpg", "name": "a.jpg", "size": 1, "kind": "image",
        "source_name": "Card", "target": p}]}),
}


def foreign(path) -> bool:
    if not isinstance(path, (str, bytes, os.PathLike)):
        return False  # file descriptors
    return os.fsdecode(path).startswith(("\\", "/"))


@pytest.fixture
def disk(monkeypatch):
    """Records every look at a path outside the drive letters, without looking."""
    looked = []

    def guard(module, name, answer):
        real = getattr(module, name)

        def guarded(*args, **kwargs):
            if args and foreign(args[0]):
                looked.append((name, args[0]))
                if isinstance(answer, Exception):
                    raise answer
                return answer
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, guarded)

    missing = FileNotFoundError("replaced by the test")
    for name in ("isdir", "isfile", "exists", "lexists"):
        guard(os.path, name, False)
    guard(os.path, "realpath", "C:\\replaced-by-the-test")
    for name in ("stat", "lstat", "scandir", "listdir"):
        guard(os, name, missing)
    guard(shutil, "disk_usage", missing)
    for module in (media_sources, media_plan):
        guard(module, "drive_type", "network")
    guard(media_sources, "volume_serial", None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: looked.append(("Popen", a)))
    return looked


def test_the_guard_itself_works(disk):
    assert os.path.isdir(NETWORK_PATHS[0]) is False
    with pytest.raises(FileNotFoundError):
        os.stat(NETWORK_PATHS[0])
    assert disk == [("isdir", NETWORK_PATHS[0]), ("stat", NETWORK_PATHS[0])]
    assert os.path.isdir(os.getcwd()) and len(disk) == 2


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_endpoints_refuse_network_paths_without_looking(client, disk, endpoint):
    for path in NETWORK_PATHS + NOT_ON_A_DRIVE:
        r = ENDPOINTS[endpoint](client, path)
        assert disk == [], path
        assert r.status_code == 400, path
        assert r.json()["detail"]["code"] == ("invalid_target" if endpoint == "plan" else "not_local"), path
    assert client.app.state.manager.current is None


def test_static_files_never_ask_the_network(client, disk):
    # Starlette's own check, made sure of here because it joins the URL to its folder.
    quiet = TestClient(client.app, base_url=BASE_URL, raise_server_exceptions=False)  # "?" is no file name: 500
    for path in NETWORK_PATHS:
        for prefix in ("", "x/"):
            assert quiet.get(f"/static/{prefix}{quote(path, safe='')}").status_code in (404, 500), path
            assert disk == [], path


def test_check_path():
    for path in ("C:\\", "c:/", "Z:\\Fotos\\2024", "j:/DCIM"):  # any letter, connected network drives too
        system.check_path(path)
    for path in NETWORK_PATHS + NOT_ON_A_DRIVE:
        with pytest.raises(system.PathError) as caught:
            system.check_path(path)
        assert caught.value.code == "not_local"
        with pytest.raises(PlanError):
            check_target_format(path)
    for path in ("", "C:", "C:folder", "folder", "..\\x", " C:\\", "1:\\", "\u00c4:\\", "CC:\\", f" \\\\{HOST}\\x"):
        with pytest.raises(system.PathError) as caught:
            system.check_path(path)
        assert caught.value.code == "invalid_path"


def test_connected_network_drives_stay_usable(client, tree, monkeypatch):
    for module in (media_sources, media_plan):
        monkeypatch.setattr(module, "drive_type", lambda path: "network")
    assert client.get("/api/folder", params={"path": str(tree)}).status_code == 200
    assert client.post("/api/media/sources", json={"path": str(tree)}, headers=WRITE_HEADERS).status_code == 201
    assert client.get("/api/media/browse", params={"path": str(tree)}).status_code == 400  # targets: local only


# ---------------------------------------------------------------- folders added before network paths were refused
def remember(media, source_id: str, path: str) -> None:
    """The list of added folders as an earlier version left it."""
    media.provider.store.parent.mkdir(parents=True, exist_ok=True)
    media.provider.store.write_text(json.dumps([{"id": source_id, "path": path, "serial": 1, "name": "share"}]),
                                    encoding="utf-8")


@pytest.fixture
def indexed(client, media, tmp_path):
    """Id of an added folder with an index, whose path the tests replace by a network path."""
    write(tmp_path / "share" / "a.jpg", 10)
    write(tmp_path / "share" / "b.mp4", 10)
    source_id = media.add_folder(str(tmp_path / "share"))["id"]
    media.start(source_id)
    media.wait(30)
    media.previews.wait(30)
    media.previews.cache.clear()  # so that a preview would need the file
    return source_id


def move_to_network(media, source_id: str, path: str) -> None:
    remember(media, source_id, path)
    db = sqlite3.connect(media.base / source_id / "index.sqlite")
    info = json.loads(db.execute("SELECT value FROM meta WHERE key = 'info'").fetchone()[0])
    info["source"]["path"] = path
    db.execute("UPDATE meta SET value = ? WHERE key = 'info'", (json.dumps(info),))
    db.commit()
    db.close()
    media.previews._sources = (-1e9, {})  # no remembered list of sources


@pytest.mark.parametrize("path", NETWORK_PATHS + NOT_ON_A_DRIVE)
def test_remembered_network_folder_is_listed_and_removed_without_looking(client, media, disk, path):
    remember(media, "dir-0123456789abcdef", path)
    [source] = client.get("/api/media/sources").json()
    assert (source["name"], source["path"], source["added"]) == ("share", path, True)
    assert (source["allowed"], source["connected"], source["total"], source["index"]) == (False, False, None, None)
    r = client.post("/api/media/index", json={"source": source["id"]}, headers=WRITE_HEADERS)
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "source_disconnected")
    assert client.delete(f"/api/media/sources/{source['id']}", headers=WRITE_HEADERS).status_code == 200
    assert client.get("/api/media/sources").json() == []
    assert json.loads(media.provider.store.read_text(encoding="utf-8")) == []
    assert disk == []


@pytest.mark.parametrize("path", NETWORK_PATHS)
def test_nothing_looks_at_a_remembered_network_folder_with_an_index(client, media, indexed, disk, path):
    move_to_network(media, indexed, path)
    [source] = client.get("/api/media/sources").json()
    assert source["allowed"] is False and source["index"]["files"] == 2

    r = client.put("/api/media/plan", headers=WRITE_HEADERS, json={"entries": [{
        "source": indexed, "path": "a.jpg", "name": "a.jpg", "size": 10, "kind": "image",
        "source_name": "share", "target": None}]})
    assert r.status_code == 200, r.text
    [entry] = client.get("/api/media/plan").json()["entries"]
    assert entry["connected"] is False
    assert len(client.get("/api/media/folder", params={"source": indexed}).json()["files"]) == 2
    for url, name in (("thumb", "a.jpg"), ("thumb", "b.mp4"), ("view", "a.jpg"), ("frames", "b.mp4")):
        r = client.get(f"/api/media/{url}", params={"source": indexed, "path": name})
        assert (r.status_code, r.json()["detail"]["code"]) == (404, "not_cached"), url
    for url in ("index", "previews"):
        r = client.post(f"/api/media/{url}", json={"source": indexed}, headers=WRITE_HEADERS)
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "source_disconnected"), url
    r = client.post("/api/media/frames", json={"source": indexed, "path": "b.mp4"}, headers=WRITE_HEADERS)
    assert r.status_code == 409
    media.previews._resumed.clear()
    assert media.previews.resume() == []
    assert disk == []


def test_removing_a_network_folder_removes_only_its_entry(client, media, indexed, disk):
    move_to_network(media, indexed, NETWORK_PATHS[0])
    assert client.delete(f"/api/media/sources/{indexed}", headers=WRITE_HEADERS).status_code == 200
    assert json.loads(media.provider.store.read_text(encoding="utf-8")) == []
    assert (media.base / indexed / "index.sqlite").exists()
    assert client.get("/api/media/sources").json() == []  # the index does not bring it back
    assert disk == []


def test_allowed_folders_say_so(client, media, indexed):
    assert [s["allowed"] for s in client.get("/api/media/sources").json()] == [True]
    media.provider.remove_folder(indexed)  # known from its index only, like an unplugged drive
    assert [(s["allowed"], s["connected"]) for s in client.get("/api/media/sources").json()] == [(True, False)]
