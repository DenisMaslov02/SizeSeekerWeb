import json
import logging
import os
import sys

import pytest
from fastapi.testclient import TestClient

from sizeseekerweb import media_plan
from sizeseekerweb.app import create_app
from sizeseekerweb.media_index import MediaIndexManager
from sizeseekerweb.media_plan import TOKEN_TTL, PlanError, TargetBrowser
from sizeseekerweb.media_preview import PreviewManager, Tools

from .conftest import BASE_URL, PORT, WRITE_HEADERS, make_junction, write
from .test_media_api import TRAVERSAL, add_and_index
from .test_media_preview import FAKE_TOOLS, FakeRunner, gallery, image_of, jpeg_bytes, put  # noqa: F401

PHOTO = "DCIM/Camera/20250131_142205.jpg"
VIDEO = "DCIM/Camera/20240101_080000.mp4"
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows paths")


def entry(source="vol-deadbeef", path=PHOTO, **changes) -> dict:
    item = {"source": source, "path": path, "name": str(path).rpartition("/")[2], "size": 1234, "kind": "image",
            "source_name": "Card (E:)", "added_at": 1764979200.5, "target": None}
    item.update(changes)
    return {k: v for k, v in item.items() if v is not ...}


def put_plan(client, *entries):
    return client.put("/api/media/plan", json={"entries": list(entries)}, headers=WRITE_HEADERS)


def get_entries(client) -> list[dict]:
    r = client.get("/api/media/plan")
    assert r.status_code == 200, r.text
    return r.json()["entries"]


def state_of(root) -> dict:
    """Everything below (and including) ``root``: kind, size, dates of change and creation, content."""
    result = {}
    for p in [root, *root.rglob("*")]:
        st = p.stat()
        result[str(p)] = (st.st_mtime_ns, st.st_ctime_ns, p.read_bytes() if p.is_file() else None)
    return result


@pytest.fixture
def plan_file(tmp_path):
    return tmp_path / "data" / "media" / "plan.json"


@pytest.fixture
def targets(tmp_path):
    """
    targets/  a.jpg (green), clip.mp4, notes.txt
              Urlaub 2/, Urlaub 10/b.png
    """
    root = tmp_path / "targets"
    put(root / "a.jpg", jpeg_bytes((400, 300), (0, 255, 0)))
    put(root / "clip.mp4", b"v" * 700)
    put(root / "notes.txt", b"no media")
    put(root / "Urlaub 10" / "b.png", b"p" * 5)
    (root / "Urlaub 2").mkdir()
    return root


@pytest.fixture
def new_client(tmp_path, manager, index, settings, scan_roots, media_registry):
    """Further app instances on the same data folder."""
    def make():
        media = MediaIndexManager(tmp_path / "data", media_registry)
        PreviewManager(media, tools=Tools(), auto=False)
        return TestClient(create_app(PORT, manager, index, settings, scan_roots, media), base_url=BASE_URL)
    return make


# ---------------------------------------------------------------- storing
def test_plan_write_needs_the_custom_header(client, plan_file):
    body = {"entries": [entry()]}
    r = client.put("/api/media/plan", json=body)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "forbidden_origin"
    foreign = {**WRITE_HEADERS, "Origin": "https://evil.example"}
    assert client.put("/api/media/plan", json=body, headers=foreign).status_code == 403
    assert get_entries(client) == [] and not plan_file.exists()


def test_plan_survives_a_restart(new_client, targets, plan_file):
    first = new_client()
    assert get_entries(first) == []
    entries = [entry(target=str(targets)), entry(path=VIDEO, kind="video"), entry("mtp-00112233445566aa", "Fotos/ä ß.jpg")]
    r = put_plan(first, *entries)
    assert r.status_code == 200 and r.json() == {"saved": 3}
    stored = [{k: v for k, v in e.items() if k not in ("connected", "indexed")} for e in get_entries(new_client())]
    assert stored == entries
    assert put_plan(first, entries[1]).status_code == 200  # replaces the whole plan
    assert [e["path"] for e in get_entries(new_client())] == [VIDEO]
    assert [p.name for p in plan_file.parent.iterdir() if p.name.startswith("plan")] == ["plan.json"]


def test_plan_fills_in_the_date_and_the_missing_target(client):
    assert put_plan(client, entry(added_at=..., target=...)).status_code == 200
    [stored] = get_entries(client)
    assert stored["added_at"] > 1.7e9 and stored["target"] is None


def test_plan_marks_the_state_of_the_source(client, gallery):
    source_id = add_and_index(client, gallery)
    put_plan(client, entry(source_id), entry(source_id, "DCIM/Camera/gone.jpg"), entry("vol-deadbeef"))
    marks = [(e["connected"], e["indexed"]) for e in get_entries(client)]
    assert marks == [(True, True), (True, False), (False, False)]
    client.app.state.media.previews.wait()
    gallery.rename(gallery.with_name("unplugged"))
    entries = get_entries(client)  # nothing is dropped, the index still knows the file
    assert [(e["connected"], e["indexed"]) for e in entries] == [(False, True), (False, False), (False, False)]


@pytest.mark.parametrize("content", [b"{ broken", b"\xff\xfe\x00", b"[]", b'{"entries": 5}', b'{"version": 2, "entries": []}',
                                     json.dumps({"entries": [entry(path="../x.jpg")]}).encode()])
def test_broken_plan_file_is_ignored_and_kept(new_client, plan_file, content, caplog):
    put(plan_file, content)
    with caplog.at_level(logging.WARNING):
        client = new_client()
    assert "plan.json" in caplog.text
    assert get_entries(client) == [] and plan_file.read_bytes() == content  # reading never touches it
    assert put_plan(client, entry()).status_code == 200
    assert len(get_entries(new_client())) == 1
    [kept] = plan_file.parent.glob("plan.broken-*.json")  # set aside, not overwritten
    assert kept.read_bytes() == content
    put_plan(client, entry(), entry(path=VIDEO))
    assert list(plan_file.parent.glob("plan.broken-*.json")) == [kept]


def test_failed_write_keeps_the_old_plan(client, plan_file, monkeypatch):
    assert put_plan(client, entry()).status_code == 200
    before = plan_file.read_bytes()

    def fail(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(media_plan.os, "replace", fail)
    r = put_plan(client, entry(path=VIDEO))
    monkeypatch.undo()
    assert r.status_code == 500 and r.json()["detail"]["code"] == "plan_not_saved"
    assert plan_file.read_bytes() == before and [e["path"] for e in get_entries(client)] == [PHOTO]


# ---------------------------------------------------------------- validation
def refused(client, code, *entries, status=400):
    before = client.get("/api/media/plan").json()
    r = put_plan(client, *entries)
    assert (r.status_code, r.json()["detail"]["code"]) == (status, code), entries
    assert client.get("/api/media/plan").json() == before


@pytest.mark.parametrize("path", [*TRAVERSAL, "", "/", "DCIM/", "DCIM//a.jpg", "./a.jpg", "DCIM\\a.jpg", "a\x00.jpg",
                                  "x" * 5000, None, 7, ["a.jpg"]])
def test_plan_rejects_source_paths_that_are_not_plainly_relative(client, path):
    refused(client, "invalid_path", entry(), entry(path=path))


def test_plan_rejects_paths_no_answer_could_carry(client):
    body = json.dumps({"entries": [entry(path="DCIM/\ud800.jpg")]})
    r = client.put("/api/media/plan", content=body, headers=WRITE_HEADERS)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "invalid_path"
    assert get_entries(client) == []


@pytest.mark.parametrize("source", ["", "C:\\", "..", "vol-xyz", "vol-deadbeef/..", "vol-deadbeef\n", "dir-", None, 7])
def test_plan_rejects_invalid_source_ids(client, source):
    refused(client, "invalid_source", entry(source))


@pytest.mark.parametrize("target", ["relative", "relative\\folder", "..", "", "C:", "C:folder", "\\folder", 5, ["C:\\"], True])
def test_plan_rejects_relative_targets(client, target):
    refused(client, "invalid_target", entry(target=target))


@windows_only
@pytest.mark.parametrize("target", ["\\\\server\\share\\x", "//server/share", "\\\\?\\C:\\Windows", "\\\\.\\C:", "C:/Windows",
                                    "C:\\Windows\\..\\Temp", "C:\\Windows\\", "C:\\a:stream", "C:\\a*", "C:\\\x00", "C:\\a "])
def test_plan_rejects_targets_that_are_not_plain_local_paths(client, target, monkeypatch):
    # Refused by their spelling: asking for a UNC path would already contact the other computer.
    monkeypatch.setattr(media_plan.os.path, "isdir", lambda p: pytest.fail("looked at the disk"))
    refused(client, "invalid_target", entry(target=target))


@windows_only
def test_plan_and_browse_reject_network_drives(client, targets, monkeypatch):
    monkeypatch.setattr(media_plan, "drive_type", lambda path: "network")
    refused(client, "not_local", entry(target=str(targets)))
    r = client.get("/api/media/browse", params={"path": str(targets)})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "not_local"


def test_new_targets_must_exist_and_are_never_created(client, targets):
    missing = targets / "missing"
    refused(client, "target_not_found", entry(target=str(missing)), status=404)
    refused(client, "target_not_found", entry(target=str(targets / "a.jpg")), status=404)
    assert not missing.exists()


def test_stored_targets_may_be_unplugged(client, targets):
    target = str(targets / "Urlaub 2")
    assert put_plan(client, entry(target=target)).status_code == 200
    (targets / "Urlaub 2").rmdir()
    assert put_plan(client, entry(target=target), entry(path=VIDEO)).status_code == 200
    assert [e["target"] for e in get_entries(client)] == [target, None]
    assert not os.path.exists(target)


@pytest.mark.parametrize("changes", [
    {"size": -1}, {"size": "12"}, {"size": 1.5}, {"size": True}, {"size": None}, {"size": 2**60}, {"size": ...},
    {"kind": "folder"}, {"kind": None}, {"kind": ["image"]}, {"kind": ...},
    {"name": "other.jpg"}, {"name": 5}, {"name": ...},
    {"source_name": None}, {"source_name": "x" * 301}, {"source_name": ...},
    {"added_at": "today"}, {"added_at": -5}, {"added_at": True},
    {"source": ...}, {"path": ...}, {"execute": True},
])
def test_plan_rejects_wrong_types(client, changes):
    refused(client, "invalid_plan", entry(**changes))


def test_plan_rejects_other_documents(client):
    for body in ("", "x", "null", "[]", "5", "{}", '{"entries": {}}', '{"entries": [5]}', '{"entries": [null]}',
                 '{"entries": [], "more": 1}', '{"entries": [], "version": 99}', "[" * 100_000,
                 json.dumps({"entries": [entry(added_at=float("nan"))]})):
        r = client.put("/api/media/plan", content=body, headers=WRITE_HEADERS)
        assert r.status_code == 400 and r.json()["detail"]["code"] == "invalid_plan", body[:60]
    refused(client, "invalid_plan", entry(), entry())  # the same file twice


def test_plan_has_a_maximum_number_of_entries(client, monkeypatch):
    monkeypatch.setattr(media_plan, "MAX_ENTRIES", 3)
    entries = [entry(path=f"DCIM/{i}.jpg") for i in range(4)]
    assert put_plan(client, *entries[:3]).status_code == 200
    refused(client, "too_many_entries", *entries, status=413)


def test_plan_has_a_maximum_size(client):
    body = b'{"entries": []' + b" " * media_plan.MAX_BODY + b"}"
    r = client.put("/api/media/plan", content=body, headers=WRITE_HEADERS)
    assert r.status_code == 413 and r.json()["detail"]["code"] == "plan_too_large"


# ---------------------------------------------------------------- browsing
def browse(client, path, **params) -> dict:
    r = client.get("/api/media/browse", params={"path": str(path), **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_browse_lists_subfolders_and_media(client, targets):
    data = browse(client, targets)
    assert data["path"] == str(targets) and data["name"] == "targets" and data["parent"] == str(targets.parent)
    assert data["folders"] == [{"name": n, "path": str(targets / n)} for n in ("Urlaub 2", "Urlaub 10")]
    assert [(f["name"], f["kind"], f["size"]) for f in data["files"]] == [
        ("a.jpg", "image", (targets / "a.jpg").stat().st_size), ("clip.mp4", "video", 700)]
    assert data["files"][0]["mtime"] == pytest.approx((targets / "a.jpg").stat().st_mtime)
    assert data["media"] == 2 and data["bytes"] == sum(f["size"] for f in data["files"]) and data["truncated"] is False
    assert data["drive"]["free"] > 0 and str(targets).startswith(data["drive"]["path"])
    assert "path" not in data["files"][0]


def test_browse_without_files_is_for_the_tree(client, targets):
    data = browse(client, targets, files="false")
    assert [f["name"] for f in data["folders"]] == ["Urlaub 2", "Urlaub 10"] and "files" not in data


def test_browse_top_of_a_drive_has_no_parent(tmp_path, monkeypatch):
    # The listing itself is faked: tests never look into real drives.
    monkeypatch.setattr(TargetBrowser, "_scan", staticmethod(lambda path, files: ([], [])))
    root = os.path.splitdrive(str(tmp_path))[0] + os.sep
    data = TargetBrowser(previews=None).browse(root, lambda p: p, files=False)
    assert data["path"] == root and data["parent"] is None and data["drive"]["path"] == root


def test_browse_checks_the_path(client, targets):
    for path, status, code in (("", 400, "invalid_path"), ("relative", 400, "invalid_path"),
                               ("..\\..", 400, "invalid_path"), (str(targets / "missing"), 404, "not_found"),
                               (str(targets / "a.jpg"), 404, "not_found"), (str(targets) + "\x00", 404, "not_found")):
        r = client.get("/api/media/browse", params={"path": path})
        assert r.status_code == status and r.json()["detail"]["code"] == code, path
    assert client.get("/api/media/browse").status_code == 422


@windows_only
@pytest.mark.parametrize("path", ["\\\\server\\share", "//server/share", "\\\\?\\C:\\", "\\\\.\\PhysicalDrive0"])
def test_browse_never_asks_the_network(client, path, monkeypatch):
    monkeypatch.setattr("sizeseekerweb.app.os.path.isdir", lambda p: pytest.fail("looked at the path"))
    r = client.get("/api/media/browse", params={"path": path})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "not_local"


@windows_only
def test_browse_skips_hidden_and_system_entries_and_links(client, targets):
    import ctypes

    for name in ("hidden", "$RECYCLE.BIN", "System Volume Information"):
        (targets / name).mkdir()
    write(targets / "hidden.jpg", 5)
    for name in ("hidden", "hidden.jpg"):
        assert ctypes.windll.kernel32.SetFileAttributesW(str(targets / name), 0x2)
    assert make_junction(targets / "junction", targets / "Urlaub 10")
    data = browse(client, targets)
    assert [f["name"] for f in data["folders"]] == ["Urlaub 2", "Urlaub 10"]
    assert [f["name"] for f in data["files"]] == ["a.jpg", "clip.mp4"]


def test_browse_reports_unreadable_folders(client, targets, monkeypatch):
    def denied(_path):
        raise PermissionError

    monkeypatch.setattr(media_plan.os, "scandir", denied)
    r = client.get("/api/media/browse", params={"path": str(targets)})
    monkeypatch.undo()
    assert r.status_code == 403 and r.json()["detail"]["code"] == "access_denied"


def test_browse_limits_the_number_of_files(client, targets, monkeypatch):
    monkeypatch.setattr(media_plan, "MAX_FILES", 1)
    data = browse(client, targets)
    assert [f["name"] for f in data["files"]] == ["a.jpg"] and data["media"] == 2 and data["truncated"] is True


def test_browse_marks_unreliable_dates(client, targets, monkeypatch):
    folder = targets / "Urlaub 2"
    april = 1_775_000_000  # 2026
    for name, mtime in (("GX010989.MP4", april), ("GX010990.MP4", april + 600), ("GX020990.MP4", 1_452_000_000),  # 2016
                        ("GX010991.MP4", april - 86400), ("photo.jpg", 1_452_000_000)):
        put(folder / name, b"x")
        os.utime(folder / name, (mtime, mtime))
    marks = [(f["name"], f["date_unreliable"]) for f in browse(client, folder)["files"]]
    # 2016 is too early for such a GoPro name, 0991 is older than 0990; other names may be that old
    assert marks == [("GX010989.MP4", False), ("GX010990.MP4", False), ("GX020990.MP4", True), ("GX010991.MP4", True),
                     ("photo.jpg", False)]
    monkeypatch.setattr(media_plan, "MAX_FILES", 4)
    assert [(f["name"], f["date_unreliable"]) for f in browse(client, folder)["files"]] == marks[:4]


# ---------------------------------------------------------------- tiles of target files
def tile(client, token):
    return client.get("/api/media/browse/thumb", params={"token": token})


def token_of(client, folder, name="a.jpg") -> str:
    return next(f["token"] for f in browse(client, folder)["files"] if f["name"] == name)


def test_target_tiles_are_served_for_tokens(client, targets):
    token = token_of(client, targets)
    r = tile(client, token)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert image_of(r.content).size == (320, 240)
    assert browse(client, targets)["files"][0]["thumb"] is True
    assert token_of(client, targets) != token  # random, not derived from the file
    assert tile(client, token).content == r.content


def test_target_tiles_are_never_served_for_anything_else(client, media, targets, monkeypatch):
    token = token_of(client, targets)
    monkeypatch.chdir(targets)  # "a.jpg" is an existing file for the server process
    with pytest.raises(PlanError) as info:  # the API refuses long paths by their length already
        TargetBrowser(media.previews).thumb(str(targets / "a.jpg"))
    assert info.value.code == "unknown_token"
    for wrong in ("", "x", token[:-1], token + "x", str(targets / "a.jpg"), "a.jpg", "../a.jpg"):
        r = tile(client, wrong)
        assert r.status_code in (404, 422), wrong
        if len(wrong) <= 64:
            assert r.status_code == 404 and r.json()["detail"]["code"] == "unknown_token", wrong
    assert client.get("/api/media/browse/thumb", params={"path": str(targets / "a.jpg")}).status_code == 422
    for url in ("/api/media/thumb", "/api/media/view"):  # nor by the endpoints for sources
        r = client.get(url, params={"source": f"target:{targets}"[:64], "path": "a.jpg"})
        assert r.status_code == 404


def test_tokens_do_not_survive_a_restart(new_client, targets):
    token = token_of(new_client(), targets)
    assert tile(new_client(), token).status_code == 404


def test_changed_target_file_gets_no_old_tile(client, targets):
    token = token_of(client, targets)
    green = tile(client, token)
    assert green.status_code == 200
    stat = (targets / "a.jpg").stat()
    put(targets / "a.jpg", jpeg_bytes((300, 300), (0, 0, 255)))
    os.utime(targets / "a.jpg", ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    r = tile(client, token)
    assert r.status_code == 404 and r.json()["detail"]["code"] == "file_changed"
    fresh = tile(client, token_of(client, targets))
    assert fresh.status_code == 200 and image_of(fresh.content).size == (300, 300)
    last = token_of(client, targets)
    (targets / "a.jpg").unlink()
    assert tile(client, last).status_code == 404


def test_tokens_expire_and_are_limited(media, targets, monkeypatch):
    now = [1000.0]
    browser = TargetBrowser(media.previews, clock=lambda: now[0])

    def tokens():
        return [f["token"] for f in browser.browse(str(targets), lambda p: p)["files"]]

    def refused_token(token):
        with pytest.raises(PlanError) as info:
            browser.thumb(token)
        return info.value.code == "unknown_token"

    first = tokens()[0]
    now[0] += TOKEN_TTL - 1
    assert browser.thumb(first)[1]
    now[0] += 1
    assert refused_token(first) and not browser._tokens
    monkeypatch.setattr(media_plan, "MAX_TOKENS", 3)
    old, new = tokens(), tokens()
    assert len(browser._tokens) == 3 and refused_token(old[0]) and browser.thumb(new[0])[1]


def test_target_videos_and_broken_files(client, targets, tmp_path, media_registry):
    r = tile(client, token_of(client, targets, "clip.mp4"))
    assert r.status_code == 503 and r.json()["detail"]["code"] == "ffmpeg_missing"
    r = tile(client, token_of(client, targets / "Urlaub 10", "b.png"))
    assert r.status_code == 404 and r.json()["detail"]["code"] == "no_preview"
    media = MediaIndexManager(tmp_path / "other", media_registry)
    runner = FakeRunner(duration=12.0)
    browser = TargetBrowser(PreviewManager(media, tools=FAKE_TOOLS, runner=runner, auto=False))
    clip = browser.browse(str(targets), lambda p: p)["files"][1]
    assert clip["duration"] is None and browser.thumb(clip["token"])[1]
    assert runner.frame_inputs() == [str(targets / "clip.mp4")]
    assert browser.browse(str(targets), lambda p: p)["files"][1]["duration"] == 12.0


# ---------------------------------------------------------------- nothing is ever executed
def test_planning_and_browsing_change_neither_target_nor_source(client, gallery, targets):
    source_id = add_and_index(client, gallery)
    client.app.state.media.previews.wait()
    before = state_of(targets), state_of(gallery)
    assert put_plan(client, entry(source_id, target=str(targets)),
                    entry(source_id, VIDEO, kind="video", target=str(targets / "Urlaub 2"))).status_code == 200
    for folder in (targets, targets / "Urlaub 2", targets / "Urlaub 10"):
        for f in browse(client, folder)["files"]:
            tile(client, f["token"])
    get_entries(client)
    assert put_plan(client).status_code == 200
    assert (state_of(targets), state_of(gallery)) == before


def test_there_is_no_way_to_execute_a_plan(client):
    methods = {(m.upper(), path) for path, item in client.app.openapi()["paths"].items() for m in item
               if path.startswith(("/api/media/plan", "/api/media/browse"))}
    assert methods == {
        ("GET", "/api/media/plan"), ("PUT", "/api/media/plan"), ("GET", "/api/media/browse"),
        ("GET", "/api/media/browse/summary"), ("GET", "/api/media/browse/thumb"),
        ("POST", "/api/media/browse/folder"), ("PATCH", "/api/media/browse/folder")}  # see test_media_folders.py


def test_removed_source_keeps_its_plan_entries(client, gallery):
    source_id = add_and_index(client, gallery)
    client.app.state.media.previews.wait()
    put_plan(client, entry(source_id))
    assert client.delete(f"/api/media/sources/{source_id}", headers=WRITE_HEADERS).status_code == 200
    [kept] = get_entries(client)
    assert kept["connected"] is False and kept["indexed"] is False
