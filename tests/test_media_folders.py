"""Creating and renaming target folders. Only in tmp_path and with fake phones."""

import errno
import json
import os
import sys
import threading

import pytest

from sizeseekerweb import media_plan, media_transfer
from sizeseekerweb.media_plan import PlanStore, path_below
from sizeseekerweb.media_transfer import TransferError, check_folder_name

from .conftest import WRITE_HEADERS, make_junction
from .test_media_delete import api, body, nothing_deleted, originals, w  # noqa: F401
from .test_media_preview import put
from .test_media_transfer import CAMERA, RED, refusal

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
URL = "/api/media/browse/folder"
JSON = {**WRITE_HEADERS, "Content-Type": "application/json"}  # not json=: httpx refuses lone surrogates


def create(client, parent, name):
    return client.post(URL, content=json.dumps({"parent": str(parent), "name": name}), headers=JSON)


def rename(client, path, name):
    return client.patch(URL, content=json.dumps({"path": str(path), "name": name}), headers=JSON)


def everything(root) -> dict:
    """All names below ``root`` as they are spelled, and the content of the files."""
    return {str(p): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


def targets(client) -> list:
    return [e["target"] for e in client.get("/api/media/plan").json()["entries"]]


def plan_for(client, *folders) -> None:
    """One file for each of these target folders."""
    client.w.plan(*[(client.w.phone.id, f"{CAMERA}/{i}.jpg", folder) for i, folder in enumerate(folders)])


def stored(client) -> list:
    """The targets another start of the app would find."""
    return [e["target"] for e in PlanStore(client.w.media).entries()]


@pytest.fixture
def ziel(api):  # noqa: F811
    """ziel/  Foto/  Fotos/2024/Mai/  Fotos/a.jpg  notes.txt"""
    root = api.w.tmp / "ziel"
    put(root / "Fotos" / "a.jpg", b"a")
    put(root / "notes.txt", b"n")
    (root / "Fotos" / "2024" / "Mai").mkdir(parents=True)
    (root / "Foto").mkdir()
    api.w.index_phone()
    return root


# ---------------------------------------------------------------- names
BAD_NAMES = {
    "name_empty": ["", " ", "   ", "\u00a0", "\t"],
    "name_control_character": ["a\x00b", "a\nb", "a\tb", "a\x1f", "a\x7f", "a\x85b", "a\u2028b"],
    "name_forbidden_character": ["a\\b", "a/b", "a:b", "a*", "a?", 'a"b', "<a", "a>", "a|b", "..\\x", "../x", "C:\\", "/",
                                 "\\\\server\\share", " a/b "],
    "name_leading_space": [" a", " a ", " CON"],
    "name_trailing": [".", "..", "...", "a.", "a ", "a. ", "CON."],
    "name_reserved": ["CON", "con", "PRN", "aux", "Nul", "COM1", "com9", "LPT1", "LPT9", "CON.txt", "nul.tar.gz", "COM1 .x",
                      "COM¹", "CONIN$"],
    "name_too_long": ["x" * 256, "😀" * 128],  # Windows counts 2 for each of these
}
GOOD_NAMES = ["Urlaub 2025", "Über uns & so (1)", "a.b", ".versteckt", "CONTACT", "COM", "COM10", "a  b", "日本", "😀" * 127,
              "x" * 255, "100 %", "e\u0301te"]


def refused_name(name) -> str | None:
    try:
        check_folder_name(name)
    except TransferError as exc:
        assert exc.status == 400
        return exc.code
    return None


def test_folder_names():
    assert {name: refused_name(name) for names in BAD_NAMES.values() for name in names} == {
        name: code for code, names in BAD_NAMES.items() for name in names}
    assert [name for name in GOOD_NAMES if refused_name(name)] == []
    assert refused_name("a\ud800") == "name_control_character"


@pytest.mark.parametrize("code", BAD_NAMES)
def test_refused_names_change_nothing(api, ziel, code):  # noqa: F811
    before = everything(api.w.tmp)
    for name in BAD_NAMES[code]:
        assert refusal(create(api, ziel, name)) == (400, code), ascii(name)
        assert refusal(rename(api, ziel / "Fotos", name)) == (400, code), ascii(name)
    assert everything(api.w.tmp) == before


def test_bodies_that_are_no_names(api, ziel):  # noqa: F811
    before = everything(api.w.tmp)
    for name in (None, 5, ["a"], {"a": 1}, True, "a\ud800"):
        assert create(api, ziel, name).status_code in (400, 422)
        assert rename(api, ziel / "Fotos", name).status_code in (400, 422)
    assert api.post(URL, json={"parent": str(ziel)}, headers=WRITE_HEADERS).status_code == 422
    assert api.patch(URL, json={"name": "x"}, headers=WRITE_HEADERS).status_code == 422
    assert everything(api.w.tmp) == before


# ---------------------------------------------------------------- creating
def test_create_a_folder(api, ziel):  # noqa: F811
    before = everything(api.w.tmp)
    r = create(api, ziel, "Über uns (1)")
    path = str(ziel / "Über uns (1)")
    assert (r.status_code, r.json()) == (201, {"path": path, "name": "Über uns (1)"})
    assert everything(api.w.tmp) == {**before, path: None}
    listed = api.get("/api/media/browse", params={"path": str(ziel)}).json()["folders"]
    assert {"path": path, "name": "Über uns (1)"} in listed
    plan_for(api, path)  # can be used right away
    assert targets(api) == [path]


@pytest.mark.parametrize("name", [n for n in GOOD_NAMES if len(n) < 100])
def test_names_are_kept_as_they_are_typed(api, ziel, name):  # noqa: F811
    assert create(api, ziel, name).json()["path"] == str(ziel / name)
    assert name in os.listdir(ziel)


def test_existing_names_are_never_taken_over(api, ziel):  # noqa: F811
    before = everything(api.w.tmp)
    names = ["Fotos", "notes.txt", *(["FOTOS", "fotos", "Notes.TXT"] if os.name == "nt" else [])]
    for name in names:
        assert refusal(create(api, ziel, name)) == (409, "name_exists")
        assert refusal(rename(api, ziel / "Foto", name)) == (409, "name_exists")
    assert everything(api.w.tmp) == before


def test_only_the_last_folder_is_made(api, ziel):  # noqa: F811
    before = everything(api.w.tmp)
    assert refusal(create(api, ziel / "missing", "x")) == (404, "not_found")
    assert refusal(create(api, ziel / "notes.txt", "x")) == (404, "not_found")
    assert refusal(rename(api, ziel / "missing", "x")) == (404, "not_found")
    assert refusal(rename(api, ziel / "notes.txt", "x")) == (404, "not_found")  # files never
    assert refusal(rename(api, ziel / "Fotos" / "a.jpg", "b.jpg")) == (404, "not_found")
    assert everything(api.w.tmp) == before


def test_writing_needs_the_custom_header(api, ziel):  # noqa: F811
    before = everything(api.w.tmp)
    foreign = {**WRITE_HEADERS, "Origin": "https://evil.example"}
    for headers in ({}, foreign):
        r = api.post(URL, json={"parent": str(ziel), "name": "x"}, headers=headers)
        assert refusal(r) == (403, "forbidden_origin")
        r = api.patch(URL, json={"path": str(ziel / "Fotos"), "name": "x"}, headers=headers)
        assert refusal(r) == (403, "forbidden_origin")
    assert everything(api.w.tmp) == before


@windows_only
@pytest.mark.parametrize("path", ["\\\\server\\share\\x", "//server/share/x", "\\\\?\\C:\\x", "\\\\.\\C:\\x", "\\x", "x", "",
                                  "C:x", "..\\x", "C:\\a\\..\\b", "C:/a", "C:\\a\\", "C:\\a ", "C:\\a:s", "C:\\a\x00", "C:\\" + "x" * 5000])
def test_paths_are_refused_by_their_spelling(api, path, monkeypatch):  # noqa: F811
    for name in ("isdir", "realpath", "lexists"):
        monkeypatch.setattr(os.path, name, lambda *a, **k: pytest.fail("looked at the disk"))
    for r in (create(api, path, "x"), rename(api, path, "x")):
        assert r.status_code == 400 and r.json()["detail"]["code"] in ("invalid_path", "not_local")


def test_network_drives_are_refused(api, ziel, monkeypatch):  # noqa: F811
    before = everything(api.w.tmp)
    monkeypatch.setattr(media_plan, "drive_type", lambda path: "network")
    assert refusal(create(api, ziel, "x")) == refusal(rename(api, ziel / "Fotos", "x")) == (400, "not_local")
    assert everything(api.w.tmp) == before


@pytest.mark.parametrize("error, made, renamed", [
    (PermissionError(errno.EACCES, "denied"), (403, "target_not_writable"), (409, "folder_locked")),
    (OSError(errno.ENOSPC, "full"), (507, "insufficient_space"), (507, "insufficient_space")),
    (OSError(errno.ENAMETOOLONG, "long"), (400, "path_too_long"), (400, "path_too_long")),
    (OSError(errno.EIO, "broken"), (500, "folder_error"), (500, "folder_error")),
])
def test_errors_of_the_disk_are_told_apart(api, ziel, monkeypatch, error, made, renamed):  # noqa: F811
    def fail(*_args):
        raise error

    plan_for(api, ziel / "Fotos")
    monkeypatch.setattr(media_transfer.os, "mkdir", fail)
    monkeypatch.setattr(media_transfer.os, "rename", fail)
    assert refusal(create(api, ziel, "x")) == made
    assert refusal(rename(api, ziel / "Fotos", "x")) == renamed
    monkeypatch.undo()
    assert targets(api) == [str(ziel / "Fotos")]


@windows_only
def test_a_folder_another_program_uses_keeps_its_name(api, ziel):  # noqa: F811
    with open(ziel / "Fotos" / "a.jpg", "rb"):
        assert refusal(rename(api, ziel / "Fotos", "x")) == (409, "folder_locked")
    assert (ziel / "Fotos").is_dir() and rename(api, ziel / "Fotos", "x").status_code == 200


# ---------------------------------------------------------------- renaming
def test_planned_targets_follow(api, ziel):  # noqa: F811
    fotos = ziel / "Fotos"
    plan_for(api, fotos, fotos / "2024" / "Mai", fotos, None, ziel / "Foto", ziel)
    content = everything(fotos)
    r = rename(api, fotos, "Bilder")
    bilder = ziel / "Bilder"
    assert (r.status_code, r.json()) == (200, {"path": str(bilder), "name": "Bilder", "moved": 3})
    assert not fotos.exists() and len(everything(bilder)) == len(content) and (bilder / "a.jpg").read_bytes() == b"a"
    expected = [str(bilder), str(bilder / "2024" / "Mai"), str(bilder), None, str(ziel / "Foto"), str(ziel)]
    assert targets(api) == stored(api) == expected
    assert rename(api, bilder / "2024", "2025").json()["moved"] == 1  # a folder on the way
    assert targets(api)[1] == str(bilder / "2025" / "Mai")


def test_only_whole_names_count(api, ziel):  # noqa: F811
    plan_for(api, ziel / "Fotos", ziel / "Foto", ziel / "Fotos" / "2024")
    assert rename(api, ziel / "Foto", "X").json()["moved"] == 1
    assert targets(api) == [str(ziel / "Fotos"), str(ziel / "X"), str(ziel / "Fotos" / "2024")]
    sep = os.sep
    assert path_below(sep.join(["C:", "Fotos"]), sep.join(["C:", "Foto"])) is None
    assert path_below(sep.join(["C:", "Foto", "x", "y"]), sep.join(["C:", "Foto"])) == ["x", "y"]
    assert path_below(sep.join(["C:", "Foto"]), "C:" + sep) == ["Foto"] and path_below("C:" + sep, "C:" + sep) == []
    assert path_below("C:" + sep, sep.join(["C:", "Foto"])) is None


@windows_only
def test_targets_follow_however_they_are_spelled(api, ziel):  # noqa: F811
    assert make_junction(api.w.tmp / "link", ziel)
    plan_for(api, str(ziel / "Fotos").upper(), str(ziel / "Fotos" / "2024").lower(), api.w.tmp / "link" / "Fotos" / "2024")
    r = rename(api, str(ziel / "Fotos").swapcase(), "Bilder")
    assert r.json()["moved"] == 3
    assert [t.lower() for t in targets(api)] == [
        str(ziel / p).lower() for p in ("Bilder", "Bilder\\2024", "Bilder\\2024")]
    assert all("Bilder" in t and os.path.isdir(t) for t in targets(api))


@windows_only
def test_targets_that_are_gone_follow_as_well(api, ziel):  # noqa: F811
    """The disk cannot tell how they are really spelled."""
    plan_for(api, str(ziel / "Fotos" / "2024" / "Mai").upper())
    (ziel / "Fotos" / "2024" / "Mai").rmdir()
    (ziel / "Fotos" / "2024").rmdir()
    assert rename(api, ziel / "Fotos", "Bilder").json()["moved"] == 1
    assert targets(api) == [str(ziel / "Bilder" / "2024" / "MAI")]
    assert path_below("C:\\ÄÖ\\FOTOS\\x", "c:\\äö\\fotos") == ["x"] and path_below("C:\\FOTOS", "c:\\foto") is None


@windows_only
def test_only_the_spelling_can_change(api, ziel):  # noqa: F811
    plan_for(api, ziel / "Fotos", ziel / "Fotos" / "2024")
    assert rename(api, ziel / "Fotos", "fOTOS").json() == {"path": str(ziel / "fOTOS"), "name": "fOTOS", "moved": 2}
    assert "fOTOS" in os.listdir(ziel)
    assert targets(api) == [str(ziel / "fOTOS"), str(ziel / "fOTOS" / "2024")]
    assert rename(api, ziel / "fOTOS", "fOTOS").status_code == 200  # nothing to do


def test_a_stale_plan_cannot_bring_the_old_name_back(api, ziel):  # noqa: F811
    """Another tab that did not notice: its write is refused as a whole, and it loads the plan again."""
    plan_for(api, ziel / "Fotos")
    old = [{k: v for k, v in e.items() if k not in ("connected", "indexed")}
           for e in api.get("/api/media/plan").json()["entries"]]
    assert rename(api, ziel / "Fotos", "Bilder").status_code == 200
    r = api.put("/api/media/plan", json={"entries": old}, headers=WRITE_HEADERS)
    assert refusal(r) == (404, "target_not_found") and targets(api) == [str(ziel / "Bilder")]


def test_too_long_paths_of_planned_targets(api, ziel, monkeypatch):  # noqa: F811
    """They would make the stored plan unreadable for the next start."""
    deep = ziel / "Fotos" / "2024" / "Mai"
    plan_for(api, deep)
    monkeypatch.setattr(media_plan, "MAX_TARGET_LENGTH", len(str(deep)))
    assert refusal(rename(api, ziel / "Fotos", "Bilder")) == (400, "path_too_long")
    assert deep.is_dir() and targets(api) == [str(deep)]
    assert refusal(create(api, deep, "x")) == (400, "path_too_long")


# ---------------------------------------------------------------- the plan cannot be stored
def broken_plan(monkeypatch):
    def fail(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(PlanStore, "_write", fail)


def test_the_folder_gets_its_name_back_if_the_plan_cannot_be_stored(api, ziel, monkeypatch):  # noqa: F811
    plan_for(api, ziel / "Fotos")
    before = everything(ziel)
    broken_plan(monkeypatch)
    assert refusal(rename(api, ziel / "Fotos", "Bilder")) == (500, "plan_not_saved")
    assert everything(ziel) == before and targets(api) == [str(ziel / "Fotos")]
    assert rename(api, ziel / "Foto", "X").json()["moved"] == 0  # nothing planned there: nothing to store
    monkeypatch.undo()
    assert stored(api) == [str(ziel / "Fotos")]


def test_the_old_name_is_taken_meanwhile(api, ziel, monkeypatch):  # noqa: F811
    plan_for(api, ziel / "Fotos")

    def fail(*_args):
        (ziel / "Fotos").mkdir()  # somebody else
        raise OSError("disk full")

    monkeypatch.setattr(PlanStore, "_write", fail)
    assert refusal(rename(api, ziel / "Fotos", "Bilder")) == (500, "renamed_not_saved")
    monkeypatch.undo()
    assert os.listdir(ziel / "Fotos") == [] and (ziel / "Bilder" / "a.jpg").is_file()
    assert targets(api) == [str(ziel / "Bilder")]  # what is true on the disk ...
    assert create(api, ziel, "Neu").status_code == 201
    assert rename(api, ziel / "Bilder", "Bilder 2").json()["moved"] == 1
    assert stored(api) == [str(ziel / "Bilder 2")]  # ... and stored with the next change


# ---------------------------------------------------------------- folders that keep their name
@pytest.fixture
def no_rename(monkeypatch):
    monkeypatch.setattr(media_transfer.os, "rename", lambda *a: pytest.fail("renamed"))


def test_drives_keep_their_name(api, ziel, monkeypatch, no_rename):  # noqa: F811
    root = os.path.splitdrive(str(ziel))[0] + os.sep
    assert refusal(rename(api, root, "x")) == (400, "drive_root")
    real = os.path.ismount
    monkeypatch.setattr(os.path, "ismount", lambda p: str(p) == str(ziel / "Fotos") or real(p))
    assert refusal(rename(api, ziel / "Fotos", "x")) == (400, "drive_root")  # a drive mounted to a folder


def test_links_keep_their_name(api, ziel, no_rename):  # noqa: F811
    if not make_junction(ziel / "link", ziel / "Fotos"):
        pytest.skip("no links here")
    assert refusal(rename(api, ziel / "link", "x")) == (400, "link_folder")


@windows_only
def test_system_folders_are_left_alone(api, ziel, no_rename):  # noqa: F811
    import ctypes

    (ziel / "$RECYCLE.BIN" / "S-1").mkdir(parents=True)
    (ziel / "System Volume Information").mkdir()
    assert ctypes.windll.kernel32.SetFileAttributesW(str(ziel / "Foto"), 0x2 | 0x4)
    assert make_junction(ziel / "link", ziel / "$RECYCLE.BIN")
    for folder in ("$RECYCLE.BIN", "$RECYCLE.BIN\\S-1", "System Volume Information", "Foto", "link\\S-1"):
        assert refusal(rename(api, ziel / folder, "x")) == (400, "system_folder")
        assert refusal(create(api, ziel / folder, "x")) == (400, "system_folder")


def test_the_data_folder_of_the_app_keeps_its_name(api, ziel, no_rename):  # noqa: F811
    w = api.w  # noqa: F811
    data = w.media.base.parent
    for folder in (data, data.parent, w.media.base):
        assert refusal(rename(api, folder, "x")) == (400, "app_folder")
    if make_junction(w.tmp.parent / f"{w.tmp.name}-link", w.tmp):
        link = w.tmp.parent / f"{w.tmp.name}-link"
        try:
            assert refusal(rename(api, link / "data", "x")) == (400, "app_folder")
        finally:
            os.rmdir(link) if os.name == "nt" else os.unlink(link)


# ---------------------------------------------------------------- runs
def in_use(client, *folders):
    before = everything(client.w.tmp / "ziel"), targets(client)
    for folder in folders:
        assert refusal(rename(client, folder, "x")) == (409, "folder_in_use"), folder
    assert (everything(client.w.tmp / "ziel"), targets(client)) == before


def test_folders_of_a_run_keep_their_name(api, ziel):  # noqa: F811
    w = api.w  # noqa: F811
    cam = w.index_cam(a__jpg=b"a")
    put(w.cam / "sub" / "b.jpg", b"b")
    w.plan((w.phone.id, RED, ziel / "Fotos" / "2024"), (cam, "a.jpg", ziel / "Fotos" / "2024"))
    reached, gate = threading.Event(), threading.Event()
    w.phone.on_block = lambda *a: (reached.set(), gate.wait(10))
    run = w.start("copy")
    assert reached.wait(10)
    try:
        in_use(api, ziel / "Fotos" / "2024", ziel / "Fotos", ziel, ziel / "Fotos" / "2024" / "Mai")  # itself, above, below
        in_use(api, w.cam, w.cam / "sub")  # an original waits there
        if os.name == "nt":
            in_use(api, str(ziel / "Fotos").upper())
        if make_junction(w.tmp / "link", ziel):
            in_use(api, w.tmp / "link" / "Fotos")
        assert rename(api, ziel / "Foto", "Foto 2").status_code == 200  # not concerned
        assert create(api, ziel / "Fotos", "Neu").status_code == 201
    finally:
        gate.set()
    w.finish(run)
    assert run.state == "done" and [f.status for f in run.files] == ["copied", "copied"]
    assert rename(api, ziel / "Fotos", "Bilder").json()["moved"] == 2


def test_folders_of_a_deletion_keep_their_name(api, ziel):  # noqa: F811
    w = api.w  # noqa: F811
    run = w.moved((w.index_cam(a__jpg=b"a"), "a.jpg", ziel / "Fotos"))
    reached, gate = threading.Event(), threading.Event()
    w.shell.does = lambda path: (reached.set(), gate.wait(10), w.shell.recycle(path))[2]
    w.transfers.delete(run.id, body([1]))
    assert reached.wait(10)
    try:
        in_use(api, ziel / "Fotos", ziel, w.cam)
    finally:
        gate.set()
    w.transfers.wait()
    assert originals(run) == [("recycled", None)]
    assert rename(api, ziel / "Fotos", "Bilder").status_code == 200


def test_no_run_starts_with_old_paths_while_a_folder_is_renamed(api, ziel, monkeypatch):  # noqa: F811
    w = api.w  # noqa: F811
    w.plan((w.index_cam(a__jpg=b"a"), "a.jpg", ziel / "Foto"))
    reached, gate, runs, real = threading.Event(), threading.Event(), [], media_transfer._rename_folder

    def slow(old, new):
        real(old, new)
        reached.set()
        gate.wait(10)  # renamed on the disk, not yet in the plan

    monkeypatch.setattr(media_transfer, "_rename_folder", slow)
    renaming = threading.Thread(target=rename, args=(api, ziel / "Foto", "Neu"))
    starting = threading.Thread(target=lambda: runs.append(w.start("copy")))
    renaming.start()
    assert reached.wait(10)
    starting.start()
    starting.join(0.3)
    assert starting.is_alive() and runs == [] and w.transfers.run is None
    gate.set()
    renaming.join(10)
    starting.join(10)
    w.finish(runs[0])
    assert [(f.status, f.target) for f in runs[0].files] == [("copied", str(ziel / "Neu"))]
    assert (ziel / "Neu" / "a.jpg").read_bytes() == b"a"


def test_nothing_is_renamed_while_a_run_starts(api, ziel, monkeypatch):  # noqa: F811
    w = api.w  # noqa: F811
    w.plan((w.phone.id, RED, ziel / "Foto"))
    reached, gate, reading, copying, answers = (threading.Event(), threading.Event(), threading.Event(),
                                                threading.Event(), [])
    w.phone.on_block = lambda *a: (copying.set(), reading.wait(10))
    real = media_transfer.RunLog

    def slow(*args, **kwargs):
        reached.set()
        gate.wait(10)  # the paths were taken from the plan, the run is not known yet
        return real(*args, **kwargs)

    monkeypatch.setattr(media_transfer, "RunLog", slow)
    starting = threading.Thread(target=w.start)
    renaming = threading.Thread(target=lambda: answers.append(refusal(rename(api, ziel / "Foto", "Neu"))))
    starting.start()
    assert reached.wait(10)
    renaming.start()
    renaming.join(0.3)
    assert renaming.is_alive() and (ziel / "Foto").is_dir()
    gate.set()
    renaming.join(10)
    assert answers == [(409, "folder_in_use")]
    reading.set()
    starting.join(10)
    w.finish(w.transfers.run)
    assert [f.status for f in w.transfers.run.files] == ["copied"]


def test_originals_stay_if_the_folder_of_their_copies_was_renamed(api, ziel):  # noqa: F811
    """The run knows the copies by their old path: not found means not deleted."""
    w = api.w  # noqa: F811
    run = w.moved((w.index_cam(a__jpg=b"a"), "a.jpg", ziel / "Fotos" / "2024"), (w.phone.id, RED, ziel / "Fotos" / "2024"))
    assert all(f.deletable for f in run.files)
    assert rename(api, ziel / "Fotos", "Bilder").json()["moved"] == 2
    with nothing_deleted(w):
        w.delete(run)
    assert originals(run) == [("kept", "copy_missing")] * 2
    assert sorted(p.name for p in (ziel / "Bilder" / "2024").iterdir()) == ["Mai", "a.jpg", "red.jpg"]
