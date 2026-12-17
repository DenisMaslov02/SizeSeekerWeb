"""A file of a phone shown in Explorer: folder opened, file selected, nothing else.

The shell namespace is a fake here: no test uses COM, starts Explorer or opens anything.
"""

import inspect
import os
import re
import subprocess
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from sizeseekerweb import foreground, shell_reveal
from sizeseekerweb.app import create_app
from sizeseekerweb.shell_reveal import THIS_PC, Node, RevealError

from .conftest import BASE_URL, PORT, WRITE_HEADERS, stop_previews
from .test_media_api import TRAVERSAL, add_and_index
from .test_media_phone import CAMERA, GOPRO, Phone, Setup
from .test_media_preview import gallery  # noqa: F401
from .test_ui_texts import I18N_JS, MEDIA_JS, texts

DEVICE_ID = "\\\\?\\usb#vid_04e8&pid_6860&ms_comp_mtp&samsung_android#6&2b1d8b1&0&0000#{6ac27878-a6fa-4155-ba85-f98f491d4f33}"
PHONE = f"{THIS_PC}\\{DEVICE_ID}"
RED = f"{CAMERA}/red.jpg"
AVAILABLE = shell_reveal.available  # before the fixture replaces it


class FakeShell:
    """The shell namespace: "This PC" with a drive and the phone, the phone with its folders and files.

    ``tree``: parsing name -> children. ``calls``: what was shown; ``listed``: the folders asked for.
    """

    def __init__(self, phone_name="Fake Phone", device_id=DEVICE_ID, extra_devices=()):
        self.calls, self.listed, self.entered, self.gate = [], [], 0, None
        phone = f"{THIS_PC}\\{device_id}"
        self.root = Node(("Dieser PC",), THIS_PC, folder=True)
        self.tree = {THIS_PC: [Node(("Lokaler Datenträger (C:)", "C:\\"), "C:\\", folder=True),
                               Node((phone_name,), phone, folder=True), *extra_devices]}
        storage = self.add(phone, "Phone", folder=True, parsing=f"{phone}\\SID-{{10001,,1}}")
        dcim = self.add(storage, "DCIM", folder=True)
        camera = self.add(dcim, "Camera", folder=True)
        gopro = self.add(dcim, "GoPro", folder=True)
        for name in ("red.jpg", "green.jpg", "blue.mp4"):
            self.add(camera, name)
        for name in ("GX010007.MP4", "GX010007.THM", "GL010007.LRV"):
            self.add(gopro, name)

    def add(self, parent, name, folder=False, parsing=None, names=None, stream=False):
        """A child of ``parent``; Explorer shows files without the extension, the file name has it."""
        parsing = parsing or f"{parent}\\{{object {len(self.tree)}-{name}}}"
        shown = names or ((name,) if folder else (os.path.splitext(name)[0], name))
        self.tree.setdefault(parent, []).append(Node(shown, parsing, folder=folder, stream=stream))
        self.tree.setdefault(parsing, []) if folder else None
        return parsing

    def node(self, parsing):
        return next(n for kids in self.tree.values() for n in kids if n.parsing == parsing)

    # -- what ComNamespace does
    def __enter__(self):
        self.entered += 1
        return self

    def __exit__(self, *exc):
        return None

    def this_pc(self):
        return self.root

    def children(self, node):
        if self.gate is not None:
            self.gate.wait(10)
        self.listed.append(node.parsing)
        return list(self.tree.get(node.parsing, []))

    def select(self, folder, file):
        self.calls.append(("select", folder.parsing, file.parsing))

    def open_folder(self, folder, argument):
        self.calls.append(("open_folder", folder.parsing, argument))


@pytest.fixture(autouse=True)
def nothing_real(monkeypatch):
    """No COM, no Explorer, no program: whatever would be started is recorded."""
    started = []

    def forbidden(*args, **kwargs):
        started.append(args)
        raise AssertionError(f"started {args}")

    monkeypatch.setattr(shell_reveal, "ComNamespace", forbidden)
    monkeypatch.setattr(shell_reveal.subprocess, "Popen", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "startfile", forbidden, raising=False)
    monkeypatch.setattr(shell_reveal, "available", lambda: True)
    focus = []
    monkeypatch.setattr(foreground, "explorer_windows", lambda: {1: "before"})
    monkeypatch.setattr(foreground, "focus_explorer_async", lambda before, folder: focus.append((before, folder)))
    return SimpleNamespace(started=started, focus=focus)


@pytest.fixture
def shell(monkeypatch):
    fake = FakeShell()
    monkeypatch.setattr(shell_reveal, "make_namespace", lambda: fake)
    return fake


@pytest.fixture
def api(tmp_path, manager, index, settings, scan_roots):
    phone = Phone()
    phone.device_id = DEVICE_ID  # as MtpSource has it from Windows
    s = Setup(tmp_path, phone)
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots, s.media), base_url=BASE_URL)
    yield SimpleNamespace(client=client, s=s, phone=phone,
                          post=lambda path, source=phone.id, **extra: client.post(
                              "/api/media/reveal", json={"source": source, "path": path, **extra},
                              headers=WRITE_HEADERS))
    stop_previews(s.media)


def code(r):
    return r.status_code, r.json()["detail"]["code"]


# ---------------------------------------------------------------- the way through the API
def test_a_phone_file_is_selected_in_its_folder(api, shell, nothing_real):
    r = api.post(RED)
    assert (r.status_code, r.json()) == (200, {"ok": True, "selected": True})
    storage = f"{PHONE}\\SID-{{10001,,1}}"
    dcim = next(p for p in shell.tree if p.endswith("-DCIM}"))
    camera = next(p for p in shell.tree if p.endswith("-Camera}"))
    red = next(n for n in shell.tree[camera] if "red.jpg" in n.names)
    assert shell.calls == [("select", camera, red.parsing)]
    # from "This PC" down to the folder, each listed once; the phone itself is never opened by the app
    assert shell.listed == [THIS_PC, PHONE, storage, dcim, camera]
    assert api.phone.calls == [] and nothing_real.started == []
    assert nothing_real.focus == [({1: "before"}, "Camera")]


def test_a_video_of_a_phone_too(api, shell):
    r = api.post(f"{GOPRO}/GX010007.MP4")
    assert r.json() == {"ok": True, "selected": True}
    [(what, folder, file)] = shell.calls
    assert what == "select" and shell.node(folder).names == ("GoPro",) and "GX010007.MP4" in shell.node(file).names


@pytest.mark.parametrize("path", [f"{CAMERA}/missing.jpg", f"{CAMERA}/GX010007.THM", CAMERA, "Phone", "Phone/DCIM",
                                  f"{GOPRO}/GX010007.THM", f"{GOPRO}/GL010007.LRV", f"{CAMERA}/RED.JPG"])
def test_only_files_in_the_index(api, shell, path):
    assert code(api.post(path)) == (404, "not_found")
    assert shell.calls == [] and shell.entered == 0


@pytest.mark.parametrize("path", TRAVERSAL + [
    f"{THIS_PC}\\C:\\Windows\\notepad.exe", f"{PHONE}\\SID-{{10001,,1}}", "C:\\Windows\\System32\\cmd.exe", ""])
def test_never_a_path_or_shell_name_of_the_browser(api, shell, path):
    r = api.post(path)
    assert r.status_code in (400, 404, 422), path
    assert shell.calls == [] and shell.entered == 0


def test_object_ids_and_shell_names_of_the_browser_are_ignored(api, shell):
    """Like every body of the API, unknown fields are ignored: what is shown comes from the index and the shell."""
    r = api.post(RED, object_id="o-green", parsing=f"{THIS_PC}\\C:\\Windows", pidl="AAAA", device_id="\\\\?\\usb#other",
                 folder=f"{CAMERA}/green.jpg")
    assert r.json() == {"ok": True, "selected": True}
    [(_, folder, file)] = shell.calls
    assert shell.node(file).names == ("red", "red.jpg") and shell.node(folder).names == ("Camera",)
    assert all(PHONE in name for name in (folder, file))


def test_a_phone_that_is_not_connected(api, shell):
    api.s.media.provider._phones = lambda: []
    assert code(api.post(RED)) == (409, "source_disconnected")
    assert code(api.post(RED, source="mtp-ffffffffffffffff")) == (404, "not_found")
    assert shell.calls == [] and shell.entered == 0


def test_a_local_file_keeps_its_own_way(client, gallery, shell, monkeypatch):  # noqa: F811
    source = add_and_index(client, gallery)
    r = client.post("/api/media/reveal", json={"source": source, "path": "DCIM/Camera/20250131_142205.jpg"},
                    headers=WRITE_HEADERS)
    assert code(r) == (400, "not_a_phone")
    assert shell.calls == [] and shell.entered == 0
    [listed] = client.get("/api/media/sources").json()
    assert listed["type"] == "local" and listed["reveal"] == (os.name == "nt")


def test_the_file_is_found_by_the_name_the_index_gives_it(api, shell):
    """The index writes "/" and "\\" in names of the phone as "_"; Explorer shows them as they are."""
    folder = next(p for p in shell.tree if p.endswith("-Camera}"))
    shell.tree[folder] = [n for n in shell.tree[folder] if "red.jpg" not in n.names]
    shell.add(folder, "red.jpg", names=("red",))  # only the shown name, without the extension: not this one
    shell.add(folder, "x", names=("re/d", "re/d.jpg"))
    r = api.post(RED)
    assert r.json()["selected"] is False  # "red" alone is not "red.jpg", "re/d.jpg" is "re_d.jpg": only the folder
    assert shell.calls == [("open_folder", folder, folder)]
    shell.calls.clear()
    # MtpSource.walk names it "re_d.jpg" in the index (the fake phone hands out index names)
    api.phone.files["red"] = (CAMERA, "re_d.jpg", *api.phone.files["red"][2:])
    api.phone.update()
    api.s.media.start(api.phone.id)
    api.s.media.wait()
    r = api.post(f"{CAMERA}/re_d.jpg")
    assert r.json()["selected"] is True
    [(_, _, file)] = shell.calls
    assert shell.node(file).names == ("re/d", "re/d.jpg")


def test_a_file_explorer_does_not_show_opens_only_the_folder(api, shell, nothing_real):
    folder = next(p for p in shell.tree if p.endswith("-Camera}"))
    shell.tree[folder] = [n for n in shell.tree[folder] if "red.jpg" not in n.names]
    r = api.post(RED)
    assert (r.status_code, r.json()) == (200, {"ok": True, "selected": False})
    assert shell.calls == [("open_folder", folder, folder)]
    assert nothing_real.focus == [({1: "before"}, "Camera")]


def test_two_files_of_the_same_name_select_none_of_them(api, shell):
    folder = next(p for p in shell.tree if p.endswith("-Camera}"))
    shell.add(folder, "red.jpg")
    assert api.post(RED).json()["selected"] is False
    assert [c[0] for c in shell.calls] == ["open_folder"]


def test_a_folder_explorer_does_not_show(api, shell):
    dcim = next(p for p in shell.tree if p.endswith("-DCIM}"))
    shell.tree[dcim] = [n for n in shell.tree[dcim] if n.names != ("Camera",)]
    assert code(api.post(RED)) == (404, "folder_not_found")
    shell.add(dcim, "Camera", folder=True)
    shell.add(dcim, "Camera", folder=True)
    assert code(api.post(RED)) == (409, "folder_ambiguous")
    assert shell.calls == []


def test_a_file_named_like_the_folder_is_no_folder(api, shell):
    dcim = next(p for p in shell.tree if p.endswith("-DCIM}"))
    shell.tree[dcim] = [n for n in shell.tree[dcim] if n.names != ("Camera",)]
    shell.add(dcim, "Camera")  # a file
    assert code(api.post(RED)) == (404, "folder_not_found") and shell.calls == []


def test_the_phone_is_found_by_its_device_id(api, monkeypatch):
    other = Node(("Fake Phone",), f"{THIS_PC}\\\\\\?\\usb#vid_1234&pid_5678#other#{{6ac27878}}", folder=True)
    fake = FakeShell(extra_devices=[other])  # another phone with the same name
    monkeypatch.setattr(shell_reveal, "make_namespace", lambda: fake)
    assert api.post(RED).json()["selected"] is True
    assert all(c.startswith(PHONE + "\\") for c in fake.calls[0][1:])
    assert other.parsing not in fake.listed


def test_without_the_device_id_only_a_name_that_only_the_phone_has(api, monkeypatch):
    fake = FakeShell(device_id="\\\\?\\other-form-of-id")
    monkeypatch.setattr(shell_reveal, "make_namespace", lambda: fake)
    assert api.post(RED).json()["selected"] is True
    fake = FakeShell(device_id="\\\\?\\other-form-of-id",
                     extra_devices=[Node(("Fake Phone",), f"{THIS_PC}\\uuid:media-server", folder=True)])
    monkeypatch.setattr(shell_reveal, "make_namespace", lambda: fake)
    assert code(api.post(RED)) == (409, "phone_ambiguous")
    assert fake.calls == []
    fake = FakeShell(phone_name="Another Phone", device_id="\\\\?\\other-form-of-id")
    monkeypatch.setattr(shell_reveal, "make_namespace", lambda: fake)
    assert code(api.post(RED)) == (404, "phone_not_found")
    assert fake.calls == []


# ---------------------------------------------------------------- what is never opened
@pytest.mark.parametrize("change", [
    {"parsing": "C:\\Users\\x\\Camera"},              # a folder of the file system: not a phone
    {"parsing": f'{PHONE}\\Camera" /select,"x'},     # would break out of the quotes
    {"parsing": f"{PHONE}\\Camera\\"},
    {"stream": True},                                 # e.g. a ZIP file: Explorer would open it
])
def test_only_a_folder_of_a_device_is_opened_by_its_name(api, shell, change):
    dcim = next(p for p in shell.tree if p.endswith("-DCIM}"))
    camera = next(n for n in shell.tree[dcim] if n.names == ("Camera",))
    shell.tree[camera.parsing] = []  # the file is not there: the folder alone would be opened
    for key, value in change.items():
        setattr(camera, key, value)
    shell.tree.setdefault(camera.parsing, [])
    assert code(api.post(RED)) == (500, "failed")
    assert shell.calls == []


def test_unavailable_shows_no_button_and_does_nothing(api, shell, monkeypatch):
    listed = api.client.get("/api/media/sources").json()
    assert [(s["type"], s["reveal"]) for s in listed] == [("mtp", True)]
    monkeypatch.setattr(shell_reveal, "available", lambda: False)
    listed = api.client.get("/api/media/sources").json()
    assert [(s["type"], s["reveal"]) for s in listed] == [("mtp", False)]
    assert code(api.post(RED)) == (501, "unsupported")
    assert shell.entered == 0 and shell.calls == []


def test_available_needs_windows(monkeypatch):
    monkeypatch.setattr(shell_reveal.sys, "platform", "linux")
    assert AVAILABLE() is False


def test_errors_of_the_shell_are_an_answer(api, shell, monkeypatch):
    def broken(node):
        raise OSError("-2147023174 RPC server unavailable")

    monkeypatch.setattr(shell, "children", broken)
    assert code(api.post(RED)) == (500, "failed")
    assert shell.calls == []


def test_a_phone_that_does_not_answer_does_not_hold_the_server(api, shell):
    shell.gate = threading.Event()
    try:
        with pytest.raises(RevealError) as caught:
            shell_reveal.reveal_phone_file(api.s.media.provider.sources()[0], RED, timeout=0.2)
        assert caught.value.reason == "timeout"
        assert code(api.post(RED)) == (409, "busy")  # the first one still hangs
    finally:
        shell.gate.set()
    deadline = threading.Event()
    for _ in range(100):
        if not shell_reveal._busy.locked():
            break
        deadline.wait(0.05)
    assert shell.calls == []  # given up: nothing is opened late
    shell.gate = None
    assert api.post(RED).json()["selected"] is True


def test_the_server_names_the_file_not_the_browser():
    """Paket 4 passes a source object and a path from its own scan result."""
    params = list(inspect.signature(shell_reveal.reveal_phone_file).parameters)
    assert params[:2] == ["source", "path"]
    with pytest.raises(RevealError) as caught:
        shell_reveal.reveal_phone_file(SimpleNamespace(type="local", path="C:\\"), "DCIM/x.jpg")
    assert caught.value.reason == "not_a_phone"
    with pytest.raises(RevealError) as caught:
        shell_reveal.reveal_phone_file(SimpleNamespace(type="mtp", device_id=DEVICE_ID, name="P"), "x.jpg")
    assert caught.value.reason == "folder_not_found"


def test_no_way_to_open_or_run_a_file():
    source = inspect.getsource(shell_reveal)
    for word in ("ShellExecute", "startfile", "InvokeVerb", "InvokeCommand", "CopyHere", "MoveHere", "Delete",
                 "open_for_delet", "GENERIC_WRITE", "wpd"):
        assert word not in source, word
    assert source.count("subprocess.Popen(") == 1  # explorer with the parsing name of a folder, see open_folder
    assert source.count("SHOpenFolderAndSelectItems(") == 1


# ---------------------------------------------------------------- the button
def test_the_button_of_a_phone_needs_the_answer_of_the_server():
    assert 'source?.type === "mtp" && source.connected && source.reveal' in MEDIA_JS
    assert "onclick: () => revealOnPhone(entry) }, icon(\"reveal\"), t(\"mRevealFolder\")" in MEDIA_JS
    # the button of local files still asks /api/reveal with the absolute path
    assert 'if (source?.type === "local" && source.connected && source.path) {' in MEDIA_JS
    assert "onclick: () => reveal(absolute) }" in MEDIA_JS


def test_every_answer_of_the_button_has_a_text():
    block = re.search(r"const REVEAL_ERRORS = \{(.*?)\};", MEDIA_JS, re.DOTALL).group(1)
    known = dict(re.findall(r'(\w+): "(\w+)"', block))
    assert known.keys() == shell_reveal.REASONS.keys() - {"not_a_phone"}
    assert all(texts(key) for key in set(known.values()) | {"mRevealFolderOnly", "revealed"})
    assert 'api("POST", "/api/media/reveal", { source: entry.source, path: entry.path })' in MEDIA_JS
    assert 't(result.selected ? "revealed" : "mRevealFolderOnly")' in MEDIA_JS
    assert "„Dateiübertragung“" in texts("mRevealNoPhone")[0] and "mRevealNoPhone" in I18N_JS
