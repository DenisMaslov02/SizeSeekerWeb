"""The drives page, the sources to choose from, the folder tree, the tools above the gallery and step 2 without files."""

import re

from sizeseekerweb.app import STATIC_DIR

from .test_layout_ui import MEDIA_CSS, js, rule
from .test_ui_texts import MEDIA_JS, texts

APP_JS = (STATIC_DIR / "app.js").read_text(encoding="utf-8")


def function(script: str, name: str) -> str:
    """The source of a function of ``script`` that stands on its own."""
    return re.search(rf"^(?:async )?function {name}\(.*?^\}}$", script, re.DOTALL | re.MULTILINE).group(0)


# ---------------------------------------------------------------- drives
def test_the_drives_come_in_the_order_windows_gives():
    """No sorting and nothing known by its name: the page shows /api/drives as it is."""
    shown = js(f"""
        const document = {{}}, t = (key) => key, el = () => ({{}}), message = () => null, setView = () => {{}};
        const searchPanel = () => null, drivesHeader = () => null, watchPhones = () => {{}};
        const folderHref = (path) => path, driveSpace = () => null, renderToken = 1, shown = [];
        const driveCard = (href, kind, title, label) => (shown.push([href, title, label]), {{}});
        const drives = [["J:\\\\", "Daten"], ["C:\\\\", "Windows"], ["D:\\\\", "System-reserviert"], ["E:\\\\", "System Reserved"], ["B:\\\\", ""]];
        const api = async (method, url) => (method === "GET" && url === "/api/drives" ? drives.map(([path, label]) => ({{ path, label, used: 1, free: 1, total: 2 }})) : null);
        {function(APP_JS, "renderDrives")}
        await renderDrives(1);
        done(shown);""")
    assert shown == [["J:\\", "J:", "Daten"], ["C:\\", "C:", "Windows"], ["D:\\", "D:", "System-reserviert"], ["E:\\", "E:", "System Reserved"], ["B:\\", "B:", ""]]


def test_the_title_of_a_phone_is_built_like_that_of_a_drive():
    """Large letters for what it is, small ones for its name. It opens the analysis of the phone, like a drive."""
    cards = js(f"""
        const t = (key) => key, driveCard = (...args) => args, driveSpace = (...args) => args;
        {function(APP_JS, "phoneHref")}
        {function(APP_JS, "phoneCard")}
        done([phoneCard({{ id: "mtp-1", name: "Pixel", free: 1, total: 4 }}), phoneCard({{ id: "a b", name: "Pixel", free: null, total: 4 }})]);""")
    assert cards == [["#/phone/mtp-1/", "phone", "mTypePhone", "Pixel", [3, 1, 4]], ["#/phone/a%20b/", "phone", "mTypePhone", "Pixel", None]]


# The phones behind the drives, run as they are in app.js (everything from the request for sources to the header of
# the page), in a small DOM of their own: nodes move between parents, links keep what they are.
PHONES = f"""
    class Text {{ constructor(text) {{ this.text = text; this.parentNode = null; }} get textContent() {{ return this.text; }} }}
    class Element {{
      constructor(tag, attrs) {{
        this.tag = tag; this.className = ""; this.attrs = {{}}; this.childNodes = []; this.parentNode = null;
        for (const [key, value] of Object.entries(attrs ?? {{}})) if (key === "class") this.className = value; else this.attrs[key] = value;
      }}
      get firstChild() {{ return this.childNodes[0] ?? null; }}
      get classList() {{
        const names = () => this.className.split(" ").filter(Boolean);
        return {{ add: (name) => (this.className = [...names().filter((n) => n !== name), name].join(" ")),
                 toggle: (name, on) => (this.className = [...names().filter((n) => n !== name), ...(on ? [name] : [])].join(" ")) }};
      }}
      get textContent() {{ return this.childNodes.map((n) => n.textContent).join(" "); }}
      append(...nodes) {{ for (const n of nodes) {{ detach(n); n.parentNode = this; this.childNodes.push(n); }} }}
      replaceChildren(...nodes) {{ for (const n of [...this.childNodes]) detach(n); this.append(...nodes); }}
      replaceWith(other) {{ const parent = this.parentNode, at = parent.childNodes.indexOf(this); detach(other); parent.childNodes[at] = other; other.parentNode = parent; this.parentNode = null; }}
      remove() {{ detach(this); }}
      contains(node) {{ for (let n = node; n; n = n.parentNode) if (n === this) return true; return false; }}
    }}
    const detach = (n) => {{ if (n.parentNode) n.parentNode.childNodes.splice(n.parentNode.childNodes.indexOf(n), 1); n.parentNode = null; }};
    const el = (tag, attrs, ...children) => {{
      const node = new Element(tag, attrs);
      node.append(...children.flat(Infinity).filter((c) => c != null && c !== false).map((c) => (typeof c === "object" ? c : new Text(String(c)))));
      return node;
    }};
    const document = {{ activeElement: null }}, focused = [], view = {{ focus: () => focused.push("view") }};
    const t = (key, vars) => (vars ? `${{key}} ${{Object.values(vars).join(" ")}}` : key);
    const icon = () => null, bar = () => null, formatTime = (s) => `T${{s}}`, formatSize = (n) => `${{n}} B`, formatPercent = String;
    const PHONES_MS = 16000;
    let renderToken = 1;
    {APP_JS[APP_JS.index("let sourcesRequest = null;"):APP_JS.index("function drivesHeader(")]}
    const drives = () => el("ul", {{ class: "drives" }}, driveCard("#/folder/C%3A%5C", "drive", "C:", "Windows"));
    const look = (list) => list.childNodes.map((li) => [li.firstChild.attrs.href, li.firstChild.className, li.firstChild.textContent]);
    const phone = (id, name, connected = true) => ({{ id, type: "mtp", name, connected, free: 1, total: 4 }});
    const result = (p, at) => ({{ source: p.id, root: p.name, started_at: at - 5, finished_at: at, duration: 5 }});
    const pixel = phone("mtp-1", "Pixel"), galaxy = phone("mtp-2", "Galaxy"), nokia = phone("mtp-3", "Nokia");
"""
DRIVE_C = ["#/folder/C%3A%5C", "drive", "C: Windows"]
PIXEL = ["#/phone/mtp-1/", "drive", "mTypePhone Pixel free 1 B 4 B used 75"]  # as in 1.3.0
GALAXY = ["#/phone/mtp-2/", "drive", "mTypePhone Galaxy free 1 B 4 B used 75"]


def test_an_unplugged_phone_with_a_result_stays_greyed_and_comes_back_in_the_same_link():
    seen = js(f"""{PHONES}
        const list = drives(), cards = new Map(), steps = [];
        const step = (phones, results) => (showPhones(phones, cards, list, null, results), steps.push(look(list)));
        step([pixel, galaxy], []);
        const li = list.childNodes[1], link = li.firstChild;
        step([pixel, galaxy], [result(pixel, 100)]);  // a result of a connected phone changes nothing
        document.activeElement = link;
        step([galaxy], [result(pixel, 100)]);  // Pixel unplugged, it has a result
        const same = [list.childNodes[1] === li, li.firstChild === link];
        step([], [result(pixel, 100)]);  // Galaxy unplugged, without a result
        step([pixel], [result(pixel, 100)]);  // Pixel plugged in again
        same.push(list.childNodes[1] === li, li.firstChild === link, cards.size, focused.length);
        step([], []);  // no result any more (the app was started again): gone, as before
        done([steps, same, focused]);""")
    steps, same, focused = seen
    offline = ["#/phone/mtp-1/", "drive offline", "mTypePhone Pixel phoneOfflineCard T100"]
    assert steps == [
        [DRIVE_C, PIXEL, GALAXY],
        [DRIVE_C, PIXEL, GALAXY],
        [DRIVE_C, offline, GALAXY],  # its place stays
        [DRIVE_C, offline],
        [DRIVE_C, PIXEL],  # the normal tile again, once
        [DRIVE_C],
    ]
    assert same == [True, True, True, True, 1, 0]  # the same link all the time: the focus never moved
    assert focused == ["view"]  # only when the tile with the focus went


def test_after_a_reload_the_unplugged_phones_with_a_result_come_behind_the_connected_ones():
    """Connected phones in the order of the sources, then the unplugged ones in the order of their results."""
    seen = js(f"""{PHONES}
        let sources, scans;
        const asked = [];
        const api = async (method, url) => {{
          asked.push(`${{method}} ${{url}}`);
          const answer = {{ "/api/media/sources": sources, "/api/phone-scans": scans }}[url];
          if (answer instanceof Error) throw answer;
          return answer;
        }};
        let rounds = 1, between = () => {{}};
        const setTimeout = (resolve) => (between(), (rounds -= 1) > 0 || (renderToken += 1), resolve());  // then the page is left
        const fresh = async () => {{ const list = drives(); await watchPhones(renderToken, list, null); return look(list); }};
        const seen = [];
        const usb = {{ id: "vol-1", type: "drive", name: "USB", connected: true }};
        sources = [usb, galaxy, {{ ...nokia, connected: false }}, phone("mtp-4", "Moto")];
        scans = [result(nokia, 50), result(galaxy, 150), result(pixel, 200)];
        seen.push(await fresh(), asked.splice(0));
        scans = new Error("no answer");  // as in 1.3.0
        seen.push(await fresh());
        sources = new Error("no answer"); scans = [result(pixel, 200)];
        seen.push(await fresh());
        sources = [galaxy]; rounds = 2; between = () => (scans = new Error("no answer"));
        seen.push(await fresh());  // the second round knows nothing about the results: the tile stays as it was
        done(seen);""")
    moto = ["#/phone/mtp-4/", "drive", "mTypePhone Moto free 1 B 4 B used 75"]
    nokia = ["#/phone/mtp-3/", "drive offline", "mTypePhone Nokia phoneOfflineCard T50"]
    pixel = ["#/phone/mtp-1/", "drive offline", "mTypePhone Pixel phoneOfflineCard T200"]
    assert seen == [
        [DRIVE_C, GALAXY, moto, nokia, pixel], ["GET /api/media/sources", "GET /api/phone-scans"],
        [DRIVE_C, GALAXY, moto],
        [DRIVE_C],  # nothing known about the phones: nothing shown, as before
        [DRIVE_C, GALAXY, pixel],
    ]


def test_an_unplugged_phone_is_greyed_like_a_source_of_the_gallery():
    assert "opacity" in rule(MEDIA_CSS, ".m-source.offline .m-source-icon, .drive.offline .drive-icon")
    assert '<link rel="stylesheet" href="/static/media.css">' in (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert texts("phoneOfflineCard") == ["Nicht verbunden · Stand vom {time}", "Not connected · As of {time}"]


# ---------------------------------------------------------------- sources to choose from
NODES = """
    const node = (attrs, ...children) => ({ attrs, children: children.flat().filter(Boolean), get textContent() { return this.children.map((c) => c.textContent ?? c).join(" "); } });
    const el = (tag, attrs, ...children) => node({ tag, ...attrs }, ...children), t = (key) => key;
    const formatSize = String, icon = () => null, mediaHref = (id) => `#/media/${id}`, indexInfo = (s) => `index ${s.index}`;
    const classes = (s) => sourceNotes(s).filter(Boolean).map((n) => [n.attrs.class ?? "", n.textContent]);
"""


def test_list_and_tiles_say_the_same_about_a_source():
    notes = js(f"""{NODES}
        {function(MEDIA_JS, "sourceProblem")}
        {function(MEDIA_JS, "sourceNotes")}
        const drive = {{ kind: "drive", path: "E:", connected: true, index: 5 }};
        done([drive, {{ ...drive, kind: "folder", indexing: true }}, {{ ...drive, connected: false }}, {{ ...drive, allowed: false }}].map(classes));""")
    index = ["", "index 5"]
    assert notes == [[index], [["", "E:"], index, ["m-busy", "mIndexingShort"]], [index, ["m-offline", "mDisconnected"]], [index, ["m-offline", "mNotAllowed"]]]
    for name in ("renderSourceList", "sourceTile"):
        assert function(MEDIA_JS, name).count("sourceNotes(s)") == 1
        assert not re.search(r"indexInfo|sourceProblem|s\.path|s\.indexing", function(MEDIA_JS, name))
    assert 'href: mediaHref(s.id), "data-focus": `src-${s.id}`' in MEDIA_JS and "mediaHref(s.id), symbol, s.name, label," in function(MEDIA_JS, "sourceTile")


def test_tiles_look_like_drives_and_only_show_space_that_is_known():
    tiles = js(f"""{NODES}
        const look = {{ driveCard: (...args) => ({{ firstChild: {{ args, dataset: {{}}, classList: {{ toggle() {{}} }} }} }}), driveSpace: (...args) => args }};
        {function(MEDIA_JS, "sourceKind")}
        {function(MEDIA_JS, "sourceProblem")}
        {function(MEDIA_JS, "sourceNotes")}
        {re.search(r"^const hasSpace = .*$", MEDIA_JS, re.MULTILINE).group(0)}
        {function(MEDIA_JS, "kindAndSpace")}
        {function(MEDIA_JS, "sourceTile")}
        const phone = {{ id: "p", name: "Pixel", type: "mtp", connected: true, total: 4, free: 1 }};
        done([phone, {{ ...phone, free: null }}, {{ ...phone, connected: false }}].map((s) => [...sourceTile(s).firstChild.args.slice(0, 5), kindAndSpace(s)]));""")
    card = ["#/media/p", "phone", "Pixel", "mTypePhone"]
    assert tiles == [[*card, [3, 1, 4], "mTypePhone · free"], [*card, None, "mTypePhone"], [*card, None, "mTypePhone"]]
    assert 'renderMedia(hash.slice("#/media".length), { driveCard, driveSpace });' in APP_JS
    assert "function driveCard" not in MEDIA_JS and "function driveSpace" not in MEDIA_JS  # no copy


def test_tiles_that_are_there_stay_when_the_sources_change():
    """The link keeps the focus and nothing jumps; only what is inside is new."""
    seen = js(f"""
        const keepFocus = (box, render) => render(), t = (key) => key, document = {{ activeElement: null }};
        const el = (tag, attrs, text) => `${{tag}}.${{attrs.class}} ${{text}}`;
        const sourceTile = (s) => {{
          const link = {{ className: s.cls ?? "", dataset: {{ focus: s.id }}, childNodes: [s.free], replaceChildren(...nodes) {{ this.childNodes = nodes; this.changed = (this.changed ?? 0) + 1; }} }};
          return {{ firstChild: link, isEqualNode: (other) => other.firstChild.className === link.className && other.firstChild.childNodes[0] === link.childNodes[0] }};
        }};
        const parent = (extra) => ({{ children: [], moves: 0, replaceChildren(...nodes) {{ this.children = nodes; this.moves++; for (const n of nodes) if (n === tiles) n.parentNode = this; }}, contains: () => false, ...extra }});
        const tiles = parent(), state = {{ sources: [], sourcesJson: "" }};
        const shell = {{ sourceTiles: tiles, galleryBody: parent(), meta: {{}}, title: {{}} }};
        {function(MEDIA_JS, "renderSourceTiles")}
        const seen = [];
        const now = (...sources) => {{ state.sources = sources; renderSourceTiles(); seen.push([shell.galleryBody.children[0] === tiles ? tiles.children.map((n) => [n.firstChild.dataset.focus, n.firstChild.childNodes[0], n.firstChild.changed ?? 0]) : shell.galleryBody.children[0], tiles.moves, shell.meta.textContent]); }};
        now(); state.sourcesJson = "[]"; now();
        now({{ id: "c", free: 1 }}, {{ id: "e", free: 2 }});
        const first = [...tiles.children];
        now({{ id: "c", free: 1 }}, {{ id: "e", free: 3 }});
        seen.push(first.every((n, i) => n === tiles.children[i]));
        now({{ id: "c", free: 1 }}, {{ id: "e", free: 3 }}, {{ id: "p", free: 0 }});
        done([seen, first[1] === tiles.children[1], shell.galleryBody.moves]);""")
    assert seen == [[
        ["p.loading loading", 0, ""],
        ["p.empty mNoSources", 0, ""],
        [[["c", 1, 0], ["e", 2, 0]], 1, "mPickSource"],
        [[["c", 1, 0], ["e", 3, 1]], 1, "mPickSource"],
        True,
        [[["c", 1, 0], ["e", 3, 1], ["p", 0, 0]], 2, "mPickSource"],
    ], True, 3]


def test_small_windows_do_not_show_the_sources_twice():
    below = MEDIA_CSS[MEDIA_CSS.index("@media (max-width: 750px)"):]
    assert ".m-choosing ~ .m-gallery { display: none; }" in below[:below.index("\n}\n")]
    assert rule(MEDIA_CSS, ".m-choosing ~ .m-gallery")  # nowhere else
    assert texts("mPickSource")[0] == "Wähle eine Quelle aus."


# ---------------------------------------------------------------- the folder tree
NAMES = ["Urlaub", "fuß", "Äpfel", "apfel", "Zebra", "Fuss", "10", "2", "b", "C", "straße", "STRASSE"]


def test_the_tree_keeps_the_folders_by_name_when_the_gallery_shows_them_by_size():
    seen = js(f"""
        let folderSeq = 0;
        const state = {{ sourceId: "s", path: "DCIM", sort: "size", children: new Map() }}, shell = {{ sourcesReady: null }}, shown = [];
        const folders = {NAMES}.map((name, i) => ({{ name, path: `DCIM/${{name}}`, total_bytes: 100 - i }}));
        const api = async (method, url) => ({{ folders, url }}), query = (q) => new URLSearchParams(q);
        const expandedSet = () => new Set(), ensureChildren = async () => {{}}, renderTree = () => {{}};
        const renderGallery = (data) => shown.push(data.folders.map((f) => f.name), data.url);
        {function(MEDIA_JS, "childKey")}
        {function(MEDIA_JS, "foldersByName")}
        {function(MEDIA_JS, "loadFolder")}
        await loadFolder({{ keep: true }});
        done([...shown, state.children.get(childKey("s", "DCIM")).map((f) => f.name)]);""")
    assert seen == [NAMES, "/api/media/folder?source=s&path=DCIM&sort=size", sorted(NAMES, key=str.casefold)]  # gallery as sent, tree as the server sorts names
    assert MEDIA_JS.count("state.children.set(") == 2  # the other one asks for names: sort "auto"
    assert re.search(r'sort: "auto" \}\)}`\);\n\s+state\.children\.set\(childKey\(source, p\), data\.folders\);', MEDIA_JS)


# ---------------------------------------------------------------- the tools above the gallery
def test_the_button_for_all_videos_is_short_and_says_the_whole_sentence_elsewhere():
    full, short, tiny = texts("mAddAllVideos"), texts("mAddAllVideosShort"), texts("mAddAllVideosTiny")
    assert full == ["Alle Videos dieses Ordners in den Korb", "Add all videos of this folder to the basket"]
    for whole, *parts in zip(full, short, tiny):
        assert len(parts[1]) < len(parts[0]) <= len(whole) - 14
        assert set(parts[0].lower().split()) <= set(whole.lower().split())
    assert short[0] == "Alle Videos in den Korb"
    button = re.search(r"const addAll = el\((.*?)\);\n", MEDIA_JS, re.DOTALL).group(1)
    assert 'title: t("mAddAllVideos"), "aria-label": t("mAddAllVideos")' in button
    assert 'el("span", {}, t("mAddAllVideosShort")), el("span", {}, t("mAddAllVideosTiny"))' in button
    # one of both at a time
    assert rule(MEDIA_CSS, ".m-add-all span:nth-last-child(2)").strip() == "display: none;"
    assert re.findall(r"\.m-add-all span:last-child \{ display: (\w+); \}", MEDIA_CSS) == ["none", "inline"]


def test_tools_without_words_still_have_a_name():
    assert MEDIA_CSS.count("@container m-toolbar (max-width:") == 2 and "container: m-toolbar / inline-size" in rule(MEDIA_CSS, ".m-toolbar")
    assert "display" not in rule(MEDIA_CSS, ".m-tool-word")  # out of sight, not gone: screen readers
    for key in ("mViewGrid", "mViewList"):
        assert re.search(rf'title: t\("{key}"\), onclick: .*word\(t\("{key}"\)\)\);', MEDIA_JS)
    assert 'id: "m-sort", title: t("sort")' in MEDIA_JS and 'for: "m-sort" }, word(t("sort")))' in MEDIA_JS


# ---------------------------------------------------------------- step 2 without files
def test_step_2_without_files_only_leads_back():
    """(basket known to be empty, folder opened, folded by hand) -> what is shown."""
    shown = js(f"""
        const parts = ["big", "small", "empty", "smallBack", "collapse", "lists", "expand", "smallPicked", "smallList"];
        const state = {{ basketEmpty: null, dist: {{ view: null, small: false }} }}, classes = {{}};
        const shell = {{ dist: {{ root: {{ classList: {{ toggle: (name, on) => (classes[name] = on) }} }} }} }};
        for (const part of parts) shell.dist[part] = {{ hidden: false }};
        {function(MEDIA_JS, "syncBasketSmall")}
        done([[null, null, false], [true, null, false], [true, null, true], [true, "J:", true], [true, "J:", false], [false, null, false], [false, "J:", true], [false, "J:", false]].map(([empty, view, small]) => {{
          state.basketEmpty = empty; state.dist.view = view; state.dist.small = small;
          syncBasketSmall();
          return [parts.filter((part) => !shell.dist[part].hidden).join(" "), Object.keys(classes).filter((name) => classes[name]).join(" ")];
        }}));""")
    files = "collapse lists expand smallPicked smallList"
    assert shown == [
        [f"big {files}", "unknown"],  # nothing is said about an empty basket yet
        ["big empty smallBack", "no-files"],
        ["big empty smallBack", "no-files"],  # also if it was folded while it had files
        ["small empty smallBack", "viewing no-files"],
        ["small empty smallBack", "viewing no-files"],
        [f"big {files}", ""],
        [f"small {files}", "viewing"],
        [f"big {files}", "viewing"],
    ]


def test_nothing_is_shown_before_the_basket_is_known():
    assert rule(MEDIA_CSS, ".m-dist.unknown :is(.m-dist-lists, .m-dist-small > *)").strip() == "visibility: hidden;"
    loaded = MEDIA_JS[MEDIA_JS.index("basket.load().then("):]
    assert "syncBasketSmall();" in loaded[:loaded.index("});")]
    assert "syncBasketSmall();" in function(MEDIA_JS, "renderPickLists")  # every change of the basket


def test_the_way_back_to_step_1_is_the_same_everywhere():
    build = function(MEDIA_JS, "buildDistribute")
    assert build.count("href: collectHref()") == 3 and "backs: [back, emptyBack, smallBack]" in build
    assert "...shell.dist.backs]) link.href = collectHref();" in function(MEDIA_JS, "setLast")
    assert 't("mDistBasketEmpty")), emptyBack)' in build and MEDIA_JS.count("mDistBasketEmpty") == 1
    assert 'id: "m-dist-title"' in build.split("empty,\n")[0]  # the heading stays
    assert texts("mBackToCollect")[0] == "Zurück zu „Sammeln“"
