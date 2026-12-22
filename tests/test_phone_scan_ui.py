"""The analysis of a phone in the page: the same views as for a drive, with paths of the phone's scan."""

import json
import re

import pytest

from .test_api import folder_with_share
from .test_layout_ui import STYLE_CSS, js, rule
from .test_phone_scan import api, camera_with_share, fake  # noqa: F401 - fixtures: a scanned fake phone
from .test_start_ui import APP_JS, function
from .test_ui_texts import I18N_JS, texts


def constant(name: str) -> str:
    """A ``const`` of app.js that spans several lines."""
    return re.search(rf"^const {name} = \{{.*?^\}};$", APP_JS, re.DOTALL | re.MULTILINE).group(0)


def line(name: str) -> str:
    return re.search(rf"^const {name} = .*$", APP_JS, re.MULTILINE).group(0)


PLACES = f"""
    const folderHref = (path) => `#/folder/${{encodeURIComponent(path)}}`;
    {constant("DRIVE")}
    {function(APP_JS, "phoneHref")}
    {function(APP_JS, "phonePlace")}
"""


def test_routes_of_a_phone():
    calls = js(f"""
        let renderToken = 0;
        const location = {{ hash: "" }}, view = {{ focus() {{}} }}, calls = [];
        const syncNav = () => {{}}, showCrumbs = () => {{}}, driveCard = null, driveSpace = null;
        const renderMedia = (rest) => calls.push(["media", rest]), renderDuplicates = () => calls.push(["duplicates"]);
        const renderDrives = () => calls.push(["drives"]), renderFolder = (path) => calls.push(["folder", path]);
        const renderPhone = (id, path, token) => calls.push(["phone", id, path, token === renderToken]);
        {function(APP_JS, "route")}
        for (const hash of ["#/phone/mtp-1/", "#/phone/mtp-1", "#/phone/mtp-1/Phone%2FDCIM%2FCamera", "#/phone/a%20b/x%20y",
                            "#/phone/mtp-1/%E0%A4%A", "#/folder/C%3A%5C", "#/media/mtp-1", "#/"]) {{
          location.hash = hash;
          route();
          calls.push(location.hash);
        }}
        done(calls);""")
    assert calls == [
        ["phone", "mtp-1", "", True], "#/phone/mtp-1/",
        ["phone", "mtp-1", "", True], "#/phone/mtp-1",
        ["phone", "mtp-1", "Phone/DCIM/Camera", True], "#/phone/mtp-1/Phone%2FDCIM%2FCamera",
        ["phone", "a b", "x y", True], "#/phone/a%20b/x%20y",
        "#/",  # not to be decoded: back to the drives
        ["folder", "C:\\"], "#/folder/C%3A%5C",
        ["media", "/mtp-1"], "#/media/mtp-1",
        ["drives"], "#/",
    ]


def test_a_phone_asks_its_own_scan_and_explorer_only_inside_a_storage():
    seen = js(f"""
        const asked = [], api = async (method, url, body) => (asked.push([method, url, body ?? null]), {{ scan: "status" }});
        {PLACES}
        const place = phonePlace("mtp-1");
        await place.folder("Phone/DCIM"); await place.largest(""); const status = await place.status(); await place.cancel();
        const can = (data, path) => place.canReveal(data, path);
        const on = {{ reveal: true, connected: true }};
        done([place.href("Phone/DCIM"), place.href(""), status, asked,
              [can(on, ""), can(on, "Phone"), can(on, "Phone/DCIM"), can(on, "SD card/Music/song.mp3"),
               can({{ ...on, connected: false }}, "Phone/DCIM"), can({{ ...on, reveal: false }}, "Phone/DCIM")],
              DRIVE.canReveal({{}}, "C:\\\\"), DRIVE.href("C:\\\\x"), place.texts, DRIVE.texts]);""")
    assert seen == [
        "#/phone/mtp-1/Phone%2FDCIM", "#/phone/mtp-1/", "status",
        [["GET", "/api/phone-scans/mtp-1/folder?path=Phone%2FDCIM", None],
         ["GET", "/api/phone-scans/mtp-1/largest?path=&limit=100", None],
         ["GET", "/api/phone-scans/mtp-1", None],
         ["DELETE", "/api/phone-scans/mtp-1", None]],
        [False, False, True, True, False, False],
        True, "#/folder/C%3A%5Cx",
        {"unreadable": "phoneUnreadable", "largestIntro": "phoneLargestIntro", "largestNone": "phoneLargestNone"},
        {"unreadable": "unreadable", "largestIntro": "largestIntro", "largestNone": "largestNone"},
    ]


def test_crumbs_of_a_phone():
    crumbs = js(f"""
        {function(APP_JS, "phoneHref")}
        {function(APP_JS, "phoneCrumbs")}
        const place = {{ href: (path) => phoneHref("mtp-1", path) }};
        done([phoneCrumbs({{ phone: "Pixel", path: "Phone/DCIM" }}, place), phoneCrumbs({{ phone: "Pixel", path: "" }}, place)]);""")
    assert crumbs == [[["Pixel", "#/phone/mtp-1/"], ["Phone", "#/phone/mtp-1/Phone"], ["DCIM", "#/phone/mtp-1/Phone%2FDCIM"]],
                      [["Pixel", "#/phone/mtp-1/"]]]


def test_what_a_phone_does_not_show_is_a_tile_of_its_own_and_drives_keep_theirs():
    tiles = js(f"""
        const TREEMAP_MAX = 2, t = (key, vars) => `${{key}} ${{vars?.count ?? ""}}`.trim();
        {function(APP_JS, "treemapTiles")}
        const entries = [5, 3, 2, 2, 2, 0].map((size, i) => ({{ kind: "dir", name: `d${{i}}`, size }}));
        const names = (shown) => shown.map((e) => [e.kind, e.size]);
        done([names(treemapTiles(entries)), names(treemapTiles(entries, [{{ kind: "hidden", name: "x", size: 4 }}]))]);""")
    assert tiles == [
        [["dir", 5], ["dir", 3], ["rest", 6]],  # as before: the rest at the end, whatever its size
        [["rest", 6], ["dir", 5], ["hidden", 4], ["dir", 3]],
    ]
    assert "background" in rule(STYLE_CSS, ".tile.kind-hidden")


def exported(script: str, name: str) -> str:
    """The source of an exported function of ``script`` that stands on its own, without "export"."""
    return re.search(rf"^export function {name}\(.*?^\}}$", script, re.DOTALL | re.MULTILINE).group(0).removeprefix("export ")


def shares_shown(data: dict, place: str, lang: str) -> list[dict]:
    """[list, treemap]: name -> the share of the entry as the list and as the tile of the treemap say it."""
    return js(f"""
        let lang = {json.dumps(lang)};
        {exported(I18N_JS, "formatPercent")}
        const TREEMAP_MAX = 120, t = (key) => key, icon = () => null, formatSize = (n) => `${{n}} B`;
        const node = (attrs, ...children) => ({{ attrs, children: children.flat().filter((c) => c != null && c !== false) }});
        const el = (tag, attrs, ...children) => node({{ tag, ...attrs }}, ...children);
        const squarify = (sizes) => sizes.map(() => ({{ x: 0, y: 0, w: 100, h: 50 }}));
        const ResizeObserver = class {{ observe() {{}} }};
        const box = {{ isConnected: true, getBoundingClientRect: () => ({{ width: 800, height: 400 }}), replaceChildren(...tiles) {{ this.tiles = tiles; }} }};
        {PLACES}
        {function(APP_JS, "levelClass")}
        {function(APP_JS, "bar")}
        {function(APP_JS, "revealButton")}
        {function(APP_JS, "entryRow")}
        {function(APP_JS, "treemapTiles")}
        {function(APP_JS, "drawTreemap")}
        const find = (n, pick) => (typeof n === "string" ? [] : [...(pick(n) ? [n] : []), ...n.children.flatMap((c) => find(c, pick))]);
        const data = {json.dumps(data)}, place = {place};
        drawTreemap(box, data.entries, place);
        done([
          Object.fromEntries(data.entries.map((e) => [e.name, find(entryRow(e, data, place), (n) => n.attrs.class === "pct")[0].children.join("")])),
          Object.fromEntries(box.tiles.map((tile) => [tile.attrs.title.split(" – ")[0], tile.attrs.title.match(/\\((.*)\\)$/)[1]])),
        ]);""")


@pytest.mark.parametrize(("lang", "share"), [("de", "5,2 %"), ("en", "5.2 %")])
def test_list_and_treemap_show_the_same_share_of_a_drive_folder(client, tmp_path, lang, share):
    """Rounded once, on the page: 5.2494 % is "5,2 %" in both, not "5,3 %" in the list."""
    assert shares_shown(folder_with_share(client, tmp_path), "DRIVE", lang) == [{"video": share, "rest": "95 %"}] * 2


@pytest.mark.parametrize(("lang", "share"), [("de", "5,2 %"), ("en", "5.2 %")])
def test_list_and_treemap_show_the_same_share_of_a_phone_folder(api, lang, share):
    """The case seen on a real phone, in DCIM/Camera."""
    data = camera_with_share(api)
    assert data["hidden"] is None  # no tile beside the entries: the treemap counts the same bytes as the list
    assert shares_shown(data, f"phonePlace({json.dumps(api.id)})", lang) == [{"video": share, "rest": "95 %"}] * 2


SHOW = f"""
    const node = (attrs, ...children) => ({{ attrs, children: children.flat().filter((c) => c != null && c !== false),
      addEventListener() {{}}, setAttribute() {{}} }});
    const el = (tag, attrs, ...children) => node({{ tag, ...attrs }}, ...children);
    const t = (key, vars) => (vars ? `${{key}} ${{Object.values(vars).join(" ")}}` : key);
    const icon = () => null, formatSize = (n) => `${{n}} B`, formatNumber = String, formatTime = (s) => `T${{s}}`;
    const reveal = () => {{}}, api = async () => null, renderFolder = () => {{}}, renderPhone = () => {{}};
    const ui = {{ tab: "contents" }}, renderToken = 1;
    let shown, tiles;
    const setView = (...parts) => (shown = parts.filter(Boolean));
    const drawTreemap = (box, entries, place, extra) => (tiles = extra);
    {PLACES}
    {function(APP_JS, "showFolder")}
    const text = (n) => (typeof n === "string" ? n : n.children.map(text).join(""));
    const find = (n, pick) => (typeof n === "string" ? [] : [...(pick(n) ? [n] : []), ...n.children.flatMap((c) => find(c, pick))]);
    const look = (data, place) => {{
      showFolder(data, 1, place);
      const header = shown[0];
      return {{
        up: find(header, (n) => n.attrs.tag === "a")[0].attrs.href,
        buttons: find(header, (n) => n.attrs.tag === "button").map((b) => [text(b), Boolean(b.attrs.disabled)]),
        notes: shown.slice(1).filter((n) => n.attrs.tag === "p").map((n) => [n.attrs.class, text(n)]),
        tiles,
      }};
    }};
"""


def test_a_phone_folder_shows_the_same_as_a_drive_and_what_only_a_phone_has():
    seen = js(f"""{SHOW}
        const renderContents = () => {{}}, renderLargest = () => {{}};
        const phone = {{ phone: "Pixel", name: "Pixel", path: "", parent: null, size: 10, files: 1, dirs: 2, errors: 2,
                         hidden: 5, connected: false, reveal: true, scan: {{ finished_at: 7 }}, entries: [] }};
        const storage = {{ ...phone, name: "Phone", path: "Phone", parent: "", errors: 0, hidden: null, connected: true }};
        const camera = {{ ...storage, name: "Camera", path: "Phone/DCIM/Camera", parent: "Phone/DCIM" }};
        const drive = {{ name: "x", path: "C:\\\\x", parent: "C:\\\\", size: 10, files: 1, dirs: 2, errors: 2, scan: {{ finished_at: 7 }}, entries: [] }};
        const place = phonePlace("mtp-1");
        done([look(phone, place), look(storage, place), look(camera, place), look(drive, DRIVE), look(drive)]);""")
    phone, storage, camera, drive, default = seen
    assert phone == {
        "up": "#/", "buttons": [["rescan", True]],  # nothing to select in Explorer, no scan without the phone
        "notes": [["warning", "phoneOffline T7"], ["warning", "phoneUnreadable 2"], ["intro hidden-note", "phoneHiddenNote 5 B"]],
        "tiles": [{"kind": "hidden", "name": "phoneHidden", "size": 5}],
    }
    assert storage == {"up": "#/phone/mtp-1/", "buttons": [["rescan", False]], "notes": [], "tiles": []}
    assert camera["up"] == "#/phone/mtp-1/Phone%2FDCIM" and camera["buttons"] == [["openExplorer", False], ["rescan", False]]
    assert drive == default == {"up": "#/folder/C%3A%5C", "buttons": [["openExplorer", False], ["rescan", False]],
                                "notes": [["warning", "unreadable 2"]], "tiles": []}


def test_largest_files_and_entries_of_a_phone_lead_to_its_folders():
    seen = js(f"""{SHOW}
        {function(APP_JS, "revealButton")}
        {function(APP_JS, "entryRow")}
        {function(APP_JS, "renderLargest")}
        const renderContents = () => {{}}, bar = () => null, formatPercent = String;
        ui.tab = "largest";
        const panel = {{ replaceChildren(...parts) {{ this.parts = parts; }} }};
        const rows = async (data, place, files) => {{
          place.largest = async () => files;
          await renderLargest(panel, data, 1, place);
          const [intro, table] = panel.parts;
          return [text(intro), find(table, (n) => n.attrs.class === "dir-cell").map((cell) => {{
            const link = find(cell, (n) => n.attrs.tag === "a")[0];
            return link ? [text(link), link.attrs.href] : text(cell);
          }}), find(table, (n) => n.attrs.tag === "button").length];
        }};
        const file = (path) => ({{ path, name: path.split(/[\\\\/]/).pop(), kind: "file", size: 5 }});
        const on = {{ reveal: true, connected: true }};
        const place = phonePlace("mtp-1"), drive = {{ ...DRIVE }};
        const row = (entry, data, place) => {{
          const li = entryRow(entry, data, place);
          return [li.children[0].attrs.href ?? null, find(li, (n) => n.attrs.tag === "button").length];
        }};
        done([
          await rows({{ ...on, path: "" }}, place, [file("Phone/DCIM/a.jpg"), file("top.txt")]),
          await rows({{ ...on, path: "Phone" }}, place, [file("Phone/DCIM/a.jpg"), file("Phone/b.txt")]),
          await rows({{ path: "C:\\\\x" }}, drive, [file("C:\\\\x\\\\sub\\\\a.bin"), file("C:\\\\x\\\\b.bin")]),
          row({{ kind: "dir", name: "Phone", path: "Phone", size: 1 }}, on, place),
          row({{ kind: "file", name: "a.jpg", path: "Phone/DCIM/a.jpg", size: 1 }}, on, place),
          row({{ kind: "dir", name: "sub", path: "C:\\\\x\\\\sub", size: 1 }}, {{}}, DRIVE),
        ]);""")
    assert seen == [
        ["phoneLargestIntro", [["…/Phone/DCIM", "#/phone/mtp-1/Phone%2FDCIM"], "."], 1],  # nothing beside the storages
        ["phoneLargestIntro", [["…/DCIM", "#/phone/mtp-1/Phone%2FDCIM"], "."], 2],
        ["largestIntro", [["…\\sub", "#/folder/C%3A%5Cx%5Csub"], "."], 2],
        ["#/phone/mtp-1/Phone", 0],
        [None, 1],
        ["#/folder/C%3A%5Cx%5Csub", 1],
    ]


@pytest.mark.parametrize("key", ["phoneOffline", "phoneHidden", "phoneHiddenNote", "phoneUnreadable", "phoneLargestIntro",
                                 "phoneLargestNone", "phoneInRun", "phoneDeleting", "phoneIndexing", "phoneNotConnected",
                                 "phoneRevealNoFolder", "phoneRevealAbove"])
def test_texts_of_the_phone_analysis(key):
    assert texts(key)


def test_every_reason_a_phone_is_not_scanned_has_a_text():
    seen = js(f"""
        const t = (key) => key;
        {line("PHONE_BUSY")}
        {function(APP_JS, "phoneErrorText")}
        done(["phone_in_run", "phone_deleting", "phone_indexing", "source_disconnected", "not_found", "other"].map(
          (code) => phoneErrorText({{ code, message: "m" }})));""")
    assert seen == ["phoneInRun", "phoneDeleting", "phoneIndexing", "phoneNotConnected", "notFound", "error"]
    assert texts("phoneInRun")[0] == ("Auf diesem Handy läuft gerade ein Kopier-, Prüf- oder Verschiebelauf. "
                                      "Scannen geht erst, wenn er fertig ist.")
    assert texts("phoneHiddenNote")[0].count(".") == 2  # the size, then one sentence
    for key in re.findall(r': "(\w+)"', constant("PHONE_REVEAL_ERRORS")):
        assert texts(key)
