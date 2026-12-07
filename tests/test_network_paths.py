"""Network paths are refused before anything looks at them.

No test here may ever contact a network: every function that could is replaced
first (``disk``), and answers "does not exist" should the check be missing.
"""

import os
import shutil
import subprocess
import sys
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from sizeseekerweb import media_plan, media_sources, system
from sizeseekerweb.media_plan import PlanError, check_target_format

from .conftest import BASE_URL, WRITE_HEADERS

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
