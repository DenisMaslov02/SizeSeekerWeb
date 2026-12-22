"""A phone under "Drives", analysed like a drive: scanned once, browsed in the result.

Only with fake phones. Most tests use the real walk of MtpSource over a fake WPD device that records
everything it is asked; no test opens a device, starts Explorer or writes anywhere but tmp_path.
"""

import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from sizeseekerweb import phone_scan, shell_reveal, wpd
from sizeseekerweb.app import create_app
from sizeseekerweb.media_index import MediaIndexManager
from sizeseekerweb.media_preview import PreviewManager, Tools
from sizeseekerweb.media_sources import MtpSource
from sizeseekerweb.phone_scan import PhoneBusyError, PhoneScanManager

from .conftest import BASE_URL, PORT, WRITE_HEADERS, stop_previews
from .test_api import SHARE
from .test_log_lines import LOCKED, ComError
from .test_media_delete import body, w  # noqa: F401 - a world with runs and deletions on a fake phone
from .test_media_index import MTIME, PHONE_LISTINGS, FakeMtpSource, phone_registry
from .test_media_reveal import DEVICE_ID, FakeShell, nothing_real  # noqa: F401 - autouse: no Explorer, no program
from .test_media_transfer import RED

MIB = 1024 * 1024
CAMERA = "Phone/DCIM/Camera"
FILES = 300 + 7 + 3 * MIB + 200 + 5 * MIB + 50 + 4000 + 1  # everything the fake phone shows
LISTED = sum(f.size for listing in PHONE_LISTINGS for f in listing.files)  # the phone of FakeMtpSource


def item(object_id, name, size=None, folder=False):
    return wpd.ObjectInfo(object_id, name, size, None if folder else MTIME, folder)


class FakeWpd:
    """What MtpSource.walk gets from ``wpd.open_device``: a phone with two storages.

    ``asked``: every attribute of the device that was used. ``forbidden``: calls of anything that can
    change a phone. ``held``: whether the WPD lock was held when a listing began (it must not be:
    a scan holds it for one listing at a time). ``gates``: object -> Event its listing waits for.
    """

    def __init__(self):
        self.tree = {
            wpd.ROOT: [item("s1", "Phone", folder=True), item("s2", "SD card", folder=True)],
            "s1": [item("dcim", "DCIM", folder=True), item("android", "Android", folder=True),
                   item("notes", "notes.txt", 300), item("slash", "a/b.txt", 7)],
            "dcim": [item("cam", "Camera", folder=True)],
            "cam": [item("red", "red.jpg", 3 * MIB), item("green", "green.jpg", 200), item("blue", "blue.mp4", 5 * MIB)],
            "android": [item("data", "data", folder=True), item("obb", "obb", folder=True)],
            "data": ComError(LOCKED),  # the phone does not let anybody look in
            "obb": [item("x", "x.obb", 50)],
            "s2": [item("music", "Music", folder=True)],
            "music": [item("song", "song.mp3", 4000), item("tiny", "tiny.txt", 1)],
        }
        self.failures = {"obb": 1}  # one child of obb could not be described
        self.asked, self.forbidden, self.held, self.gates, self.listed = [], [], [], {}, []
        self.waiting = threading.Event()

    @contextmanager
    def open_device(self, device_id):
        assert device_id == DEVICE_ID
        yield FakeDevice(self)

    def refuse(self, *args, **kwargs):
        self.forbidden.append(args)
        raise AssertionError("only reading is allowed")


class FakeDevice:
    def __init__(self, fake):
        object.__setattr__(self, "_fake", fake)

    def __getattribute__(self, name):
        if not name.startswith("_"):
            object.__getattribute__(self, "_fake").asked.append(name)
        return object.__getattribute__(self, name)

    def children(self, object_id):
        fake = self._fake
        fake.held.append(wpd.LOCK._is_owned())
        with wpd.LOCK:  # like wpd.Device.children
            gate = fake.gates.get(object_id)
            if gate is not None:
                fake.waiting.set()
                gate.wait(10)
            fake.listed.append(object_id)
            self.last_failures = fake.failures.get(object_id, 0)
            found = fake.tree[object_id]
            if isinstance(found, Exception):
                raise found
            return list(found)


def mtp_phone(total=20 * MIB, free=10 * MIB):
    return MtpSource(wpd.DeviceInfo(DEVICE_ID, "Pixel", "Google", "Pixel 9", "MTP: 1.00", "123", total, free))


@pytest.fixture
def fake(monkeypatch):
    fake = FakeWpd()
    monkeypatch.setattr(wpd, "open_device", fake.open_device)
    monkeypatch.setattr(wpd, "open_for_deleting", fake.refuse)
    monkeypatch.setattr(MtpSource, "open_for_delete", fake.refuse)
    monkeypatch.setattr(MtpSource, "open", fake.refuse)  # a scan only walks
    monkeypatch.setattr(phone_scan, "CONNECTED_TTL", 0.0)  # every answer asks whether the phone is there
    return fake


def client_for(media, manager, index, settings, scan_roots):
    PreviewManager(media, tools=Tools())  # no ffmpeg
    return TestClient(create_app(PORT, manager, index, settings, scan_roots, media), base_url=BASE_URL)


@pytest.fixture
def api(tmp_path, fake, manager, index, settings, scan_roots):
    plugged = [mtp_phone()]
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, plugged))
    client = client_for(media, manager, index, settings, scan_roots)
    phone_id = plugged[0].id
    base = f"/api/phone-scans/{phone_id}"

    def scan(source=phone_id):
        r = client.post(f"/api/phone-scans/{source}", headers=WRITE_HEADERS)
        assert r.status_code == 202, r.text
        client.app.state.phones.wait(source)
        return client.get(f"/api/phone-scans/{source}").json()

    yield SimpleNamespace(
        client=client, media=media, plugged=plugged, id=phone_id, base=base, scan=scan, fake=fake,
        folder=lambda path="": client.get(f"{base}/folder", params={"path": path}),
        largest=lambda path="", limit=50: client.get(f"{base}/largest", params={"path": path, "limit": limit}),
        reveal=lambda path, source=phone_id: client.post(f"/api/phone-scans/{source}/reveal", json={"path": path},
                                                         headers=WRITE_HEADERS))
    stop_previews(media)


def code(r):
    return r.status_code, r.json()["detail"]["code"]


def entries(data):
    return {e["name"]: (e["kind"], e["size"]) for e in data["entries"]}


# ---------------------------------------------------------------- what is in the result
def test_every_file_with_its_size_also_the_small_ones(api):
    status = api.scan()
    assert status["scan"]["state"] == "done"
    camera = api.folder(CAMERA).json()
    assert entries(camera) == {"red.jpg": ("image", 3 * MIB), "green.jpg": ("image", 200), "blue.mp4": ("file", 5 * MIB)}
    assert sorted(e["path"] for e in camera["entries"]) == [f"{CAMERA}/blue.mp4", f"{CAMERA}/green.jpg", f"{CAMERA}/red.jpg"]
    storage = api.folder("Phone").json()
    assert entries(storage) == {"DCIM": ("dir", 8 * MIB + 200), "Android": ("dir", 50), "notes.txt": ("file", 300),
                                "a_b.txt": ("file", 7)}  # a "/" in a name is "_", as in the index
    assert entries(api.folder("SD card/Music").json()) == {"song.mp3": ("file", 4000), "tiny.txt": ("file", 1)}
    assert (camera["parent"], storage["parent"], api.folder().json()["parent"]) == ("Phone/DCIM", "", None)


def test_sums_per_folder(api):
    api.scan()
    top = api.folder().json()
    assert (top["name"], top["phone"], top["size"], top["files"], top["dirs"]) == ("Pixel", "Pixel", FILES, 8, 8)
    assert {e["name"]: (e["size"], e["files"], e["dirs"]) for e in top["entries"]} == {
        "Phone": (FILES - 4001, 6, 5), "SD card": (4001, 2, 1)}
    storage = api.folder("Phone").json()
    assert (storage["size"], storage["files"], storage["dirs"]) == (FILES - 4001, 6, 5)
    shares = {e["name"]: e["percent"] for e in storage["entries"]}
    assert shares["DCIM"] == (8 * MIB + 200) * 100 / (FILES - 4001)


def camera_with_share(api) -> dict:
    """The folder DCIM/Camera of the phone with a video and the rest in the sizes of SHARE."""
    part, whole = SHARE
    api.fake.tree["cam"] = [item("video", "video", part), item("rest", "rest", whole - part)]
    api.scan()
    return api.folder(CAMERA).json()


def test_shares_are_not_rounded_by_the_server(api):
    """As on the real phone: rounded here to 5.25 and on the page once more, 5.2494 % was "5,3 %" in the list."""
    part, whole = SHARE
    shares = {e["name"]: e["percent"] for e in camera_with_share(api)["entries"]}
    assert shares == pytest.approx({"video": part * 100 / whole, "rest": (whole - part) * 100 / whole}, abs=1e-12)


def test_largest_files_of_all_sizes(api):
    api.scan()
    assert [(f["path"], f["size"]) for f in api.largest(limit=3).json()] == [
        (f"{CAMERA}/blue.mp4", 5 * MIB), (f"{CAMERA}/red.jpg", 3 * MIB), ("SD card/Music/song.mp3", 4000)]
    assert [(f["name"], f["kind"], f["size"]) for f in api.largest("SD card").json()] == [
        ("song.mp3", "file", 4000), ("tiny.txt", "file", 1)]
    assert len(api.largest().json()) == 8


@pytest.mark.parametrize(("total", "free", "hidden"), [
    (20 * MIB, 10 * MIB, 10 * MIB - FILES),  # used, but not shown
    (FILES + 100, 100, None),                # all shown: nothing to say
    (FILES, 100, None),                      # shows more than it says is used
    (None, None, None),                      # a locked phone says nothing about its space
])
def test_what_the_phone_does_not_show(api, total, free, hidden):
    api.plugged[:] = [mtp_phone(total, free)]
    api.scan()
    top = api.folder().json()
    assert top["hidden"] == hidden
    assert top["used"] == (total - free if total is not None else None)
    assert api.folder("Phone").json()["hidden"] is None  # belongs to no folder of the phone


def test_locked_and_incomplete_folders_count_as_unreadable(api):
    status = api.scan()
    assert status["scan"]["errors"] == 2
    assert api.folder().json()["errors"] == 2
    android = api.folder("Phone/Android").json()
    assert {e["name"]: (e["size"], e["errors"]) for e in android["entries"]} == {"data": (0, 1), "obb": (50, 1)}
    assert api.folder("Phone/Android/data").json()["entries"] == []
    assert api.folder(CAMERA).json()["errors"] == 0


def test_answers_say_when_the_scan_began_and_ended(api):
    before = time.time()
    status = api.scan()
    scan, result = status["scan"], status["result"]
    assert before <= scan["started_at"] <= scan["finished_at"] <= time.time()
    assert (result["started_at"], result["finished_at"]) == (scan["started_at"], scan["finished_at"])
    assert result["duration"] == pytest.approx(scan["finished_at"] - scan["started_at"])
    assert api.folder().json()["scan"] == result


# ---------------------------------------------------------------- scanning
def test_cancelling_keeps_the_result_before(api):
    api.scan()
    gate = api.fake.gates["cam"] = threading.Event()
    assert api.client.post(api.base, headers=WRITE_HEADERS).status_code == 202
    assert api.fake.waiting.wait(10)
    assert code(api.client.post(api.base, headers=WRITE_HEADERS)) == (409, "phone_scan_running")
    assert api.client.get(api.base).json()["scan"]["state"] == "running"
    assert api.client.delete(api.base, headers=WRITE_HEADERS).json() == {"cancelled": True}
    gate.set()
    api.client.app.state.phones.wait(api.id)
    status = api.client.get(api.base).json()
    assert (status["scan"]["state"], status["scan"]["stopped_by"]) == ("cancelled", None)
    assert api.fake.listed[-1] == "cam"  # nothing after the folder it was listing
    assert api.client.delete(api.base, headers=WRITE_HEADERS).json() == {"cancelled": False}
    assert api.folder().json()["size"] == FILES  # the result before


def test_a_cancelled_first_scan_has_no_result(api):
    gate = api.fake.gates["cam"] = threading.Event()
    api.client.post(api.base, headers=WRITE_HEADERS)
    assert api.fake.waiting.wait(10)
    api.client.delete(api.base, headers=WRITE_HEADERS)
    gate.set()
    api.client.app.state.phones.wait(api.id)
    assert code(api.folder()) == (409, "not_scanned") and code(api.largest()) == (409, "not_scanned")
    assert api.client.get(api.base).json()["result"] is None


def test_only_reading_device_methods_one_folder_at_a_time(api):
    api.scan()
    assert set(api.fake.asked) == {"children", "last_failures"}
    assert api.fake.forbidden == []
    assert len(api.fake.held) == 9 and not any(api.fake.held)  # wpd.LOCK only inside a listing


def test_the_result_stays_readable_after_unplugging(api):
    api.scan()
    connected = api.folder(CAMERA).json()
    assert connected["connected"] is True
    api.plugged.clear()
    unplugged = api.folder(CAMERA).json()
    assert unplugged["connected"] is False and unplugged["entries"] == connected["entries"]
    assert unplugged["scan"] == connected["scan"]
    assert api.largest().json()[0]["name"] == "blue.mp4"
    assert api.client.get(api.base).json()["connected"] is False
    assert code(api.client.post(api.base, headers=WRITE_HEADERS)) == (409, "source_disconnected")
    assert code(api.reveal(f"{CAMERA}/red.jpg")) == (409, "source_disconnected")


def test_a_phone_that_cannot_be_opened(api, monkeypatch):
    def unplugged(device_id):
        raise OSError("ERROR_DEVICE_NOT_CONNECTED")

    monkeypatch.setattr(wpd, "open_device", unplugged)
    status = api.scan()
    assert (status["scan"]["state"], status["scan"]["error"], status["result"]) == ("error", "ERROR_DEVICE_NOT_CONNECTED", None)


# ---------------------------------------------------------------- the results the drives page keeps
RESULTS = "/api/phone-scans"


def test_finished_results_are_listed_also_after_unplugging_without_asking_a_phone(api, monkeypatch):
    """The drives page keeps an unplugged phone with a result: it learns from here which ones, also after a reload."""
    assert api.client.get(RESULTS).json() == []
    status = api.scan()
    listed = api.client.get(RESULTS).json()
    assert listed == [{"source": api.id, **status["result"]}] and listed[0]["root"] == "Pixel"
    api.plugged.clear()
    monkeypatch.setattr(api.client.app.state.phones, "_phones", lambda: pytest.fail("the list asked for the phones"))
    assert api.client.get(RESULTS).json() == listed


def test_only_finished_results_are_listed(api, monkeypatch):
    """Running, cancelled or failed is no result; a cancelled or failed scan after one leaves it as it was."""
    gate = api.fake.gates["cam"] = threading.Event()
    assert api.client.post(api.base, headers=WRITE_HEADERS).status_code == 202
    assert api.fake.waiting.wait(10)
    assert api.client.get(RESULTS).json() == []  # running
    api.client.delete(api.base, headers=WRITE_HEADERS)
    gate.set()
    api.client.app.state.phones.wait(api.id)
    assert api.client.get(api.base).json()["scan"]["state"] == "cancelled"
    assert api.client.get(RESULTS).json() == []
    real_open = wpd.open_device

    def unplugged(device_id):
        raise OSError("ERROR_DEVICE_NOT_CONNECTED")

    monkeypatch.setattr(wpd, "open_device", unplugged)
    assert api.scan()["scan"]["state"] == "error"
    assert api.client.get(RESULTS).json() == []
    monkeypatch.setattr(wpd, "open_device", real_open)
    done = api.scan()["result"]
    monkeypatch.setattr(wpd, "open_device", unplugged)
    assert api.scan()["scan"]["state"] == "error"
    assert api.client.get(RESULTS).json() == [{"source": api.id, **done}]


def test_results_are_listed_in_the_order_they_were_finished(tmp_path):
    first = FakeMtpSource(PHONE_LISTINGS)
    second = FakeMtpSource(PHONE_LISTINGS, source_id="mtp-99887766554433aa", name="Other")
    phones = PhoneScanManager(MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [first, second])))
    for phone in (first, second, first):  # scanned again: its new result is the last one
        phones.start(phone.id)
        phones.wait(phone.id)
    assert [(r["source"], r["root"]) for r in phones.results()] == [(second.id, "Other"), (first.id, "Fake Phone")]


def test_the_list_of_results_is_only_for_our_own_page(api):
    api.scan()
    assert [r["source"] for r in api.client.get(RESULTS).json()] == [api.id]
    r = api.client.get(RESULTS, headers={"host": f"evil.example:{PORT}"})  # DNS rebinding
    assert (r.status_code, r.json()) == (403, {"detail": {"code": "forbidden_host"}})
    assert api.client.post(RESULTS, headers=WRITE_HEADERS).status_code == 405  # only reading


# ---------------------------------------------------------------- only what is in the result
@pytest.mark.parametrize("path", ["..", "Phone/../SD card", "/Phone", "C:/Windows", "C:\\Windows", "\\\\server\\share",
                                  "//server/share", "Phone/./DCIM", "a\x00b"])
def test_paths_that_are_not_plainly_relative_are_refused(api, path):
    api.scan()
    assert code(api.folder(path)) == (400, "invalid_path")
    assert code(api.largest(path)) == (400, "invalid_path")
    assert code(api.reveal(path)) == (400, "invalid_path")


@pytest.mark.parametrize("path", ["Phone/Nope", "Phone/notes.txt", "phone", "dcim", "red", "s1", wpd.ROOT])
def test_paths_outside_the_result_are_refused(api, path, monkeypatch):
    api.scan()
    asked = []
    monkeypatch.setattr(shell_reveal, "reveal_phone_file", lambda *args: asked.append(args))
    assert code(api.folder(path)) == (404, "not_found")
    assert code(api.largest(path)) == (404, "not_found")
    if path != "Phone/notes.txt":
        assert code(api.reveal(path)) == (404, "not_found")
    assert code(api.reveal("")) == (404, "not_found") and code(api.reveal("Phone/DCIM/red.jpg")) == (404, "not_found")
    assert asked == []


@pytest.mark.parametrize("source", ["vol-12345678", "dir-0123456789abcdef", "mtp-XYZ", "mtp-1", "C:", "x" * 65])
def test_other_ids_are_refused(api, source):
    api.scan()
    for r in (api.client.get(f"/api/phone-scans/{source}/folder"), api.client.get(f"/api/phone-scans/{source}"),
              api.client.post(f"/api/phone-scans/{source}", headers=WRITE_HEADERS),
              api.reveal(f"{CAMERA}/red.jpg", source)):
        assert r.status_code in (404, 422), (source, r.text)


def test_another_phone_has_its_own_result(api):
    api.scan()
    other = "mtp-0123456789abcdef"
    assert code(api.client.get(f"/api/phone-scans/{other}/folder")) == (409, "not_scanned")
    assert code(api.client.post(f"/api/phone-scans/{other}", headers=WRITE_HEADERS)) == (409, "source_disconnected")
    assert code(api.reveal(f"{CAMERA}/red.jpg", other)) == (409, "not_scanned")
    assert api.client.get(f"/api/phone-scans/{other}").json() == {"scan": None, "result": None, "connected": False}


def test_writing_requests_need_the_custom_header(api):
    assert api.client.post(api.base).status_code == 403
    assert api.client.delete(api.base).status_code == 403
    assert api.client.post(f"{api.base}/reveal", json={"path": f"{CAMERA}/red.jpg"}).status_code == 403
    assert api.fake.listed == []


# ---------------------------------------------------------------- Explorer
@pytest.fixture
def shell(monkeypatch):
    fake = FakeShell()
    monkeypatch.setattr(shell_reveal, "make_namespace", lambda: fake)
    return fake


def test_files_and_folders_are_selected_in_explorer(api, shell):
    api.scan()
    assert api.folder().json()["reveal"] is True
    camera = next(p for p in shell.tree if p.endswith("-Camera}"))
    dcim = next(p for p in shell.tree if p.endswith("-DCIM}"))
    red = next(n for n in shell.tree[camera] if "red.jpg" in n.names)
    assert api.reveal(f"{CAMERA}/red.jpg").json() == {"ok": True, "selected": True}
    assert api.reveal(CAMERA).json() == {"ok": True, "selected": True}
    assert shell.calls == [("select", camera, red.parsing), ("select", dcim, camera)]
    assert code(api.reveal("Phone")) == (404, "folder_not_found")  # a storage is beside the phone, not in a folder
    assert len(shell.calls) == 2


def test_no_explorer_where_it_cannot_show_a_phone(api, monkeypatch):
    api.scan()
    monkeypatch.setattr(shell_reveal, "available", lambda: False)
    assert api.folder(CAMERA).json()["reveal"] is False
    assert code(api.reveal(f"{CAMERA}/red.jpg")) == (501, "unsupported")


# ---------------------------------------------------------------- never beside a run or the media index
def test_not_while_the_media_index_reads_the_phone(tmp_path, manager, index, settings, scan_roots):
    gate = threading.Event()
    phone = FakeMtpSource(PHONE_LISTINGS, gate=gate)
    other = FakeMtpSource(PHONE_LISTINGS, source_id="mtp-99887766554433aa", name="Other")
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone, other]))
    client = client_for(media, manager, index, settings, scan_roots)
    try:
        media.start(phone.id)
        assert phone.walking.wait(10)
        r = client.post(f"/api/phone-scans/{phone.id}", headers=WRITE_HEADERS)
        assert code(r) == (409, "phone_indexing") and r.json()["detail"]["message"]
        assert client.post(f"/api/phone-scans/{other.id}", headers=WRITE_HEADERS).status_code == 202  # another phone
        client.app.state.phones.wait(other.id)
        assert client.get(f"/api/phone-scans/{other.id}/folder").json()["size"] == LISTED
    finally:
        gate.set()
        media.wait()
    assert client.post(f"/api/phone-scans/{phone.id}", headers=WRITE_HEADERS).status_code == 202
    client.app.state.phones.wait(phone.id)
    stop_previews(media)


def held_run(w, phone, gate):
    """A run that copies a file of the (indexed) phone and waits while it reads it."""
    reading = threading.Event()
    w.phone.on_block = lambda name, count, position: (reading.set(), gate.wait(10))
    w.plan((phone, RED))
    run = w.start("copy")
    assert reading.wait(10)
    return run


def test_not_while_a_run_reads_the_phone_but_beside_one_of_another_phone(w):  # noqa: F811
    other = FakeMtpSource(PHONE_LISTINGS, source_id="mtp-99887766554433aa", name="Other")
    w.media.provider._phones = lambda: [w.phone, other]
    phones = PhoneScanManager(w.media)
    gate = threading.Event()
    run = held_run(w, w.index_phone(), gate)
    with pytest.raises(PhoneBusyError) as caught:
        phones.start(w.phone.id)
    assert caught.value.reason == "phone_in_run"
    phones.start(other.id)
    phones.wait(other.id)
    assert phones.result(other.id).root.size == LISTED
    gate.set()
    w.finish(run)
    phones.start(w.phone.id)
    phones.wait(w.phone.id)
    assert phones.result(w.phone.id).state == "done"


def test_not_while_originals_are_deleted_from_the_phone(w):  # noqa: F811
    phones = PhoneScanManager(w.media)
    run = w.moved((w.index_phone(), RED))
    gate, deleting = threading.Event(), threading.Event()
    w.phone.on_delete = lambda name: (deleting.set(), gate.wait(10), w.phone.remove(name))[2]
    w.transfers.delete(run.id, body([1]))
    assert deleting.wait(10)
    with pytest.raises(PhoneBusyError) as caught:
        phones.start(w.phone.id)
    assert caught.value.reason == "phone_deleting"
    gate.set()
    w.transfers.wait(30)
    assert run.deletion.state == "done"
    assert phones.busy(w.phone.id) is None


def test_a_run_that_starts_during_a_scan_goes_on_and_the_scan_gives_way(w):  # noqa: F811
    phones = PhoneScanManager(w.media)
    phone = w.index_phone()
    w.phone.walking.clear()
    walk_gate, run_gate = threading.Event(), threading.Event()
    w.phone.gate = walk_gate
    scan = phones.start(phone)
    assert w.phone.walking.wait(10)
    run = held_run(w, phone, run_gate)  # the scan waits before its first folder
    walk_gate.set()
    phones.wait(phone)
    assert (scan.state, scan.stopped_by) == ("cancelled", "phone_in_run")
    assert phones.status(phone)["scan"]["stopped_by"] == "phone_in_run"
    run_gate.set()
    w.finish(run)
    assert run.state == "done" and [f.status for f in run.files] == ["copied"]


# ---------------------------------------------------------------- drives stay as they are
def test_the_phone_is_no_drive(api, tree):
    api.scan()
    client = api.client
    assert client.get("/api/scans/current").json() is None
    status = client.get("/api/scans/all").json()
    assert status["scanned"] == [] and api.id not in status["roots"]
    for url in ("/api/folder", "/api/largest"):
        assert code(client.get(url, params={"path": api.id})) == (400, "invalid_path")
    r = client.post("/api/scans", json={"path": api.id}, headers=WRITE_HEADERS)
    assert code(r) == (400, "invalid_path")
    assert client.post("/api/scans", json={"path": str(tree)}, headers=WRITE_HEADERS).status_code == 202  # beside it
    client.app.state.manager.current.wait(30)
    assert client.get("/api/folder", params={"path": str(tree)}).json()["scanned"] is True
