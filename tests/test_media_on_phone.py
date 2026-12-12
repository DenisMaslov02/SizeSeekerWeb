"""Windows 11 shows the files of phones in ``CrossDevice`` in the folder of the user. That looks like a folder of the
PC, but a "copy" there is the original on the phone. Here it is a plain folder in tmp_path (see conftest.py)."""

import os
import string
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from sizeseekerweb import media_plan, media_transfer, system
from sizeseekerweb.media_plan import PlanStore
from sizeseekerweb.media_transfer import TransferError

from .conftest import WRITE_HEADERS, make_junction
from .test_media_delete import api, body, events, nothing_deleted, originals, w  # noqa: F401
from .test_media_folders import create, everything, rename
from .test_media_index import MTIME, index_folder
from .test_media_plan import entry, put_plan
from .test_media_preview import put
from .test_media_transfer import RED, broken_off, content, refusal, results

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
ON_PHONE = (400, "on_phone")


@pytest.fixture
def pixel(tmp_path) -> Path:
    folder = tmp_path / "profile" / "CrossDevice" / "Pixel 10 von Denis"
    (folder / "DCIM").mkdir(parents=True)
    return folder


def junction(link, target) -> Path:
    if not make_junction(link, target):
        pytest.skip("no junctions here")
    return link


@contextmanager
def phones_elsewhere():
    """As if the phone came to its folder only afterwards."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(media_plan, "user_folders", lambda: {os.path.abspath(os.sep + "nobody")})
        yield


def becomes_phone(monkeypatch, folder) -> None:
    monkeypatch.setattr(media_plan, "user_folders", lambda: {str(folder)})


# ---------------------------------------------------------------- which folders are meant
def itself(tmp, pixel):
    return pixel.parent


def below(tmp, pixel):
    return pixel / "DCIM"


def another_case(tmp, pixel):
    return str(pixel).swapcase()


def short_name(tmp, pixel):
    import ctypes

    buffer = ctypes.create_unicode_buffer(1000)
    ctypes.windll.kernel32.GetShortPathNameW(str(pixel), buffer, 1000)
    if "~" not in Path(buffer.value).parent.name:
        pytest.skip("no short names on this drive")
    return buffer.value


def behind_a_junction(tmp, pixel):
    return junction(tmp / "link", pixel.parent) / pixel.name


def a_junction(tmp, pixel):
    return junction(tmp / "link", pixel)


def a_junction_above(tmp, pixel):
    return junction(tmp / "link", tmp / "profile") / "CrossDevice" / pixel.name / "DCIM"


def a_junction_inside(tmp, pixel):
    """What is in CrossDevice is a link itself."""
    (tmp / "storage").mkdir()
    junction(pixel.parent / "Other phone", tmp / "storage")
    return junction(tmp / "link", pixel.parent) / "Other phone"


def where_a_junction_leads(tmp, pixel):
    """CrossDevice is a link itself."""
    os.rename(pixel.parent, tmp / "storage")
    junction(pixel.parent, tmp / "storage")
    return tmp / "storage" / pixel.name


WAYS = [itself, below, behind_a_junction, a_junction, a_junction_above, a_junction_inside, where_a_junction_leads]
WAYS += [pytest.param(way, marks=windows_only) for way in (another_case, short_name)]


def refused_everywhere(client, folder) -> None:
    before = everything(client.w.tmp)
    assert os.path.isdir(folder)
    assert refusal(put_plan(client, entry(target=str(folder)))) == ON_PHONE
    assert refusal(create(client, folder, "Neu")) == ON_PHONE
    assert refusal(rename(client, folder, "Neu")) == ON_PHONE
    assert everything(client.w.tmp) == before and client.get("/api/media/plan").json()["entries"] == []


@pytest.mark.parametrize("way", WAYS)
def test_no_target_on_a_phone(api, tmp_path, pixel, way):  # noqa: F811
    folder = way(tmp_path, pixel)
    refused_everywhere(api, folder)
    assert api.get("/api/media/browse", params={"path": str(folder)}).status_code == 200  # looking is fine


@windows_only
def test_no_target_on_a_phone_with_a_letter_of_its_own(api, pixel):  # noqa: F811
    used = {root[0].upper() for root in system.list_drive_roots()}
    letter = next(c for c in reversed(string.ascii_uppercase) if c not in used) + ":"
    if subprocess.run(["subst", letter, str(pixel.parent)], capture_output=True).returncode:
        pytest.skip("no subst here")
    try:
        refused_everywhere(api, f"{letter}\\{pixel.name}")
        refused_everywhere(api, f"{letter}\\")
    finally:
        subprocess.run(["subst", letter, "/D"], check=True, capture_output=True)


def test_other_folders_are_no_phones(api, tmp_path, pixel):  # noqa: F811
    profile = tmp_path / "profile"
    for folder in (profile, profile / "CrossDeviceX", profile / "Cross", profile / "Fotos" / "CrossDevice",
                   tmp_path / "CrossDevice", tmp_path / "profile2" / "CrossDevice"):
        folder.mkdir(parents=True, exist_ok=True)
        assert put_plan(api, entry(target=str(folder))).status_code == 200
        assert create(api, folder, "Neu").status_code == 201
        assert rename(api, folder / "Neu", "Neuer").status_code == 200


def test_no_folder_becomes_the_one_of_the_phones(api, tmp_path):  # noqa: F811
    """Nobody has used a phone yet: Windows would take the folder for its own later."""
    (tmp_path / "profile" / "Fotos").mkdir(parents=True)
    for name in ("CrossDevice", *(["crossdevice"] if os.name == "nt" else [])):
        assert refusal(create(api, tmp_path / "profile", name)) == ON_PHONE
        assert refusal(rename(api, tmp_path / "profile" / "Fotos", name)) == ON_PHONE
    assert os.listdir(tmp_path / "profile") == ["Fotos"]


def test_without_the_folder_of_the_user(api, tmp_path, pixel, monkeypatch):  # noqa: F811
    """It does not exist: nothing is a phone. Nobody knows where it is: the name alone counts."""
    (tmp_path / "Fotos").mkdir()
    becomes_phone(monkeypatch, tmp_path / "missing")
    assert put_plan(api, entry(target=str(pixel))).status_code == 200
    assert put_plan(api, entry()).status_code == 200
    monkeypatch.setattr(media_plan, "user_folders", set)
    assert refusal(put_plan(api, entry(target=str(pixel)))) == ON_PHONE
    assert put_plan(api, entry(target=str(tmp_path / "Fotos"))).status_code == 200


@windows_only
def test_the_folder_of_the_user(tmp_path, monkeypatch):
    real = os.environ["USERPROFILE"]
    assert os.path.normcase(real) in {os.path.normcase(folder) for folder in system.user_folders()}
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Windows knows better, but both count
    found = {os.path.normcase(folder) for folder in system.user_folders()}
    assert found == {os.path.normcase(real), os.path.normcase(str(tmp_path))}
    for name in ("USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
        monkeypatch.delenv(name, raising=False)
    assert [os.path.normcase(folder) for folder in system.user_folders()] == [os.path.normcase(real)]


# ---------------------------------------------------------------- a run
def test_a_stored_target_on_a_phone_does_not_block_the_basket(api, pixel):  # noqa: F811
    w = api.w  # noqa: F811
    phone = w.index_phone()
    put(pixel / "red.jpg", content("red"))  # the original itself, as Windows shows it
    with phones_elsewhere():
        w.plan((phone, RED, pixel))
    w.plan((phone, RED, pixel), (phone, RED.replace("red", "x")))  # other changes are still possible
    assert [e["target"] for e in PlanStore(w.media).entries()] == [str(pixel), str(w.target)]
    before = everything(w.tmp)
    error = api.get("/api/media/runs/check").json()["error"]
    assert (error["code"], error["target"]) == ("on_phone", str(pixel))
    for mode in ("copy", "move"):
        r = api.post("/api/media/runs", json={"mode": mode}, headers=WRITE_HEADERS)
        assert refusal(r) == ON_PHONE and r.json()["detail"]["target"] == str(pixel)
    assert w.transfers.run is None and everything(w.tmp) == before


def test_a_target_that_is_on_a_phone_by_now(w, monkeypatch):  # noqa: F811
    phone, cam, target = w.index_phone(), w.index_cam(a__jpg=b"a"), w.tmp / "CrossDevice"
    put(target / "red.jpg", content("red"))
    w.plan((phone, RED, target), (cam, "a.jpg", target))
    real = media_transfer.TransferRun._process

    def process(self, f):
        becomes_phone(monkeypatch, w.tmp)
        real(self, f)

    monkeypatch.setattr(media_transfer.TransferRun, "_process", process)
    run = w.run("move")
    assert results(run) == [("skipped", "on_phone")] * 2 and not any(f.deletable for f in run.files)
    assert w.names(target) == {"red.jpg": content("red")} and events(w, run, "part") == []


def test_originals_in_the_folder_of_a_phone_are_copied_but_never_deletable(w, pixel):  # noqa: F811
    for name in ("a.jpg", "b.jpg"):
        os.utime(put(pixel / "DCIM" / name, name.encode()), (MTIME, MTIME))
    put(w.target / "b.jpg", b"b.jpg")
    source = index_folder(w.media, pixel)
    link = index_folder(w.media, junction(w.tmp / "link", pixel / "DCIM"))
    w.plan((source, "DCIM/a.jpg"), (source, "DCIM/b.jpg"), (link, "a.jpg"))
    assert results(w.run("copy")) == [("copied", None), ("already_saved", None), ("already_saved", None)]
    (w.target / "a.jpg").unlink()
    run = w.run("move")
    assert results(run) == [("copied", "on_phone"), ("already_saved", "on_phone"), ("already_saved", "on_phone")]
    assert not any(f.deletable for f in run.files) and run.status()["deletable"]["files"] == 0
    assert w.names() == {"a.jpg": b"a.jpg", "b.jpg": b"b.jpg"}
    preview = w.transfers.delete_preview(run.id)
    assert preview["files"] == 0 and [r["reason"] for r in preview["refused"]] == ["on_phone"] * 3
    for nr in (1, 2, 3):
        with pytest.raises(TransferError) as caught:
            w.transfers.delete(run.id, body([nr]))
        assert caught.value.code == "not_deletable"
    assert w.shell.asked == [] and w.names(pixel / "DCIM") == {"a.jpg": b"a.jpg", "b.jpg": b"b.jpg"}


# ---------------------------------------------------------------- right before deleting
def test_an_original_that_is_on_a_phone_by_now(w, monkeypatch):  # noqa: F811
    folder = w.tmp / "CrossDevice"
    put(folder / "a.jpg", b"a")
    run = w.moved((index_folder(w.media, folder), "a.jpg"))
    assert run.files[0].deletable
    becomes_phone(monkeypatch, w.tmp)
    assert w.delete(run).state == "done"
    assert originals(run) == [("kept", "on_phone")] and w.shell.asked == [] and w.names(folder) == {"a.jpg": b"a"}


def test_a_copy_that_is_on_a_phone_by_now(w, monkeypatch):  # noqa: F811
    phone, cam, target = w.index_phone(), w.index_cam(a__jpg=b"a"), w.tmp / "CrossDevice"
    target.mkdir()
    run = w.moved((phone, RED, target), (cam, "a.jpg", target))
    assert all(f.deletable for f in run.files)
    becomes_phone(monkeypatch, w.tmp)
    with nothing_deleted(w):
        assert w.delete(run).state == "done"
    assert originals(run) == [("kept", "on_phone")] * 2


def test_clean_up_removes_nothing_from_a_phone(w, pixel):  # noqa: F811
    part = broken_off(w, folder=pixel)
    w.transfers.clean_up()
    assert part.read_bytes() == b"unfinished"
    with phones_elsewhere():
        w.transfers.clean_up()
    assert not part.exists()
