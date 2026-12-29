"""The open details of the media area when their source is plugged in again ("Quelle nicht verbunden").

The details, the enlarged view and the buttons of a video run as they are in media.js and player.js, by node, in a
small page without a browser. The server is a stand-in that answers as the real one does without the source.
"""

import re

import pytest

from sizeseekerweb.app import STATIC_DIR

from .test_layout_ui import function, js
from .test_ui_texts import MEDIA_JS

PLAYER_JS = (STATIC_DIR / "player.js").read_text(encoding="utf-8")
PLAYER_RULES_JS = (STATIC_DIR / "player_rules.js").read_text(encoding="utf-8")
ZOOM_RULES_JS = (STATIC_DIR / "zoom_rules.js").read_text(encoding="utf-8")


def part(start: str, end: str) -> str:
    """Everything of media.js from one heading of a part up to the next one named."""
    begin = MEDIA_JS.index(f"// ------------------------------------------------------------------ {start}\n")
    return MEDIA_JS[begin:MEDIA_JS.index(f"// ------------------------------------------------------------------ {end}\n", begin)]


def constant(name: str) -> str:
    return re.search(rf"^const {name} = .*?;(?: //[^\n]*)?\n", MEDIA_JS, re.DOTALL | re.MULTILINE).group(0)


def module(script: str) -> str:
    """A module without its imports, which the page below stands in for."""
    return re.sub(r"^export ", "", re.sub(r"^import .*\n", "", script, flags=re.MULTILINE), flags=re.MULTILINE)


PAGE = r"""
// ---- a page without a browser: only what media.js and player.js use of one
const pending = new Set(); // <img> with a new address: the "browser" loads them in flush()
let active = null;
class FakeText {
  constructor(data) { this.data = data; this.parentNode = null; }
  get textContent() { return this.data; }
}
class FakeNode {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.attributes = {};
    this.childNodes = [];
    this.parentNode = null;
    this.listeners = {};
    this.className = "";
    this.hidden = false;
    this.disabled = false;
    this.dataset = {};
    this.style = { transform: "", setProperty(name, value) { this[name] = value; } };
    this.loads = 0;
  }
  get children() { return this.childNodes.filter((n) => n instanceof FakeNode); }
  get firstChild() { return this.childNodes[0] ?? null; }
  get classList() {
    const names = () => this.className.split(" ").filter(Boolean);
    const list = {
      add: (name) => { if (!names().includes(name)) this.className = [...names(), name].join(" "); },
      remove: (name) => { this.className = names().filter((n) => n !== name).join(" "); },
      toggle: (name, on = !names().includes(name)) => { (on ? list.add : list.remove)(name); return on; },
      contains: (name) => names().includes(name),
    };
    return list;
  }
  setAttribute(name, value) {
    if (name === "hidden" || name === "disabled") { this[name] = true; return; }
    this.attributes[name] = String(value);
    if (name === "src" && this.tagName === "IMG") pending.add(this);
  }
  getAttribute(name) { return this.attributes[name] ?? null; }
  removeAttribute(name) {
    if (name === "hidden" || name === "disabled") this[name] = false;
    delete this.attributes[name];
  }
  get id() { return this.attributes.id ?? ""; }
  get src() { return this.attributes.src ?? ""; }
  set src(value) { this.setAttribute("src", value); }
  get title() { return this.attributes.title ?? ""; }
  set title(value) { this.attributes.title = String(value); }
  append(...nodes) {
    for (let node of nodes) {
      if (!(node instanceof FakeNode || node instanceof FakeText)) node = new FakeText(String(node));
      if (node.parentNode) node.parentNode.childNodes = node.parentNode.childNodes.filter((n) => n !== node);
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }
  replaceChildren(...nodes) {
    for (const node of this.childNodes) node.parentNode = null;
    this.childNodes = [];
    this.append(...nodes);
  }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.childNodes = this.parentNode.childNodes.filter((n) => n !== this);
    this.parentNode = null;
  }
  get textContent() { return this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(value) { this.replaceChildren(...(value === "" || value == null ? [] : [String(value)])); }
  get isConnected() {
    for (let n = this; n; n = n.parentNode) if (n === document.body) return true;
    return false;
  }
  contains(other) {
    for (let n = other; n; n = n.parentNode) if (n === this) return true;
    return false;
  }
  addEventListener(type, listener) { (this.listeners[type] ??= []).push(listener); }
  fire(type, more = {}) {
    const event = { type, target: this, currentTarget: this, detail: 1, preventDefault() {}, ...more };
    for (const listener of [...(this.listeners[type] ?? [])]) listener(event);
  }
  matches(selector) {
    return selector.split(",").some((one) => {
      const [, tag, classes, attrs] = one.trim().match(/^([a-z0-9]*)((?:\.[\w-]+)*)((?:\[[\w-]+(?:=[^\]]*)?\])*)$/);
      if (tag && this.tagName !== tag.toUpperCase()) return false;
      if (classes.split(".").filter(Boolean).some((name) => !this.classList.contains(name))) return false;
      return [...attrs.matchAll(/\[([\w-]+)(?:=([^\]]*))?\]/g)].every(([, name, value]) => {
        if (name === "open") return Boolean(this.open);
        return value === undefined ? name in this.attributes : this.attributes[name] === value.replace(/^"|"$/g, "");
      });
    });
  }
  closest(selector) {
    for (let n = this; n instanceof FakeNode; n = n.parentNode) if (n.matches(selector)) return n;
    return null;
  }
  querySelectorAll(selector) {
    const found = [];
    const walk = (node) => node.children.forEach((child) => { if (child.matches(selector)) found.push(child); walk(child); });
    walk(this);
    return found;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
  focus() { active = this; }
  getBoundingClientRect() { return { x: 0, y: 0, left: 0, top: 0, width: 1200, height: 700, right: 1200, bottom: 700 }; }
  getClientRects() { return [this.getBoundingClientRect()]; }
  get offsetWidth() { return 1200; }
  setPointerCapture() {}
  showModal() { this.open = true; }
  close(value) {
    if (!this.open) return;
    this.open = false;
    this.returnValue = value ?? "";
    this.fire("close");
  }
  load() { this.loads += 1; }
  play() { this.playing = true; return Promise.resolve(); }
  pause() { this.playing = false; }
  decode() {
    const size = server.picture(this.src);
    if (!size) return Promise.reject(new Error("no picture"));
    [this.naturalWidth, this.naturalHeight] = [size.w, size.h];
    return Promise.resolve();
  }
}
const document = {
  body: new FakeNode("body"),
  get activeElement() { return active?.isConnected ? active : this.body; },
  createElement: (tag) => new FakeNode(tag),
  getElementById: (id) => document.body.querySelectorAll("*").find((n) => n.id === id) ?? null,
  querySelector: (selector) => document.body.querySelector(selector),
};
FakeNode.prototype.matches = ((matches) => function (selector) { return selector === "*" || matches.call(this, selector); })(FakeNode.prototype.matches);
const window = { devicePixelRatio: 1, scrollTo() {}, scrollBy() {} };
class ResizeObserver { observe() {} disconnect() {} }

// ---- ui.js and i18n.js
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value == null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "style") for (const [prop, v] of Object.entries(value)) node.style.setProperty(prop, v);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) if (child != null && child !== false) node.append(child);
  return node;
}
const icon = (name, cls = "icon") => el("span", { class: cls, "aria-hidden": "true" });
const fill = (node, ...children) => node.replaceChildren(...children.flat().filter((child) => child != null && child !== false));
const bar = () => { const fill = el("span"); return { node: el("span", {}, fill), fill }; };
const t = (key) => key;
const formatSize = String, formatDuration = String, formatTime = String, formatPercent = String, formatNumber = String;
const showToast = () => {}, reveal = () => {};
class ApiError extends Error {
  constructor(message, status, code) { super(message); this.status = status; this.code = code; }
}

// ---- the server, as it answers with and without the source
const PREVIEW = { w: 1600, h: 1067 }, ORIGINAL = { w: 6000, h: 4000 }, STILL = { w: 640, h: 360 };
const server = {
  connected: false, // the source "s"
  playable: false, // GET /play is ready even without it
  framesError: "not_cached", // GET /frames without the source
  viewCached: false, // the preview of the picture is in the cache
  noPreview: false, // the picture cannot be shown at all
  gap: null, // the list of sources says connected, but the phone is not ready: every file fails with this code
  hold: false, // GET /frames waits for release()
  release: null,
  requests: [],
  sources: () => [{ id: "s", name: "Karte", type: "local", kind: "drive", path: "E:\\", connected: server.connected }],
  picture(src) {
    const path = src.split("?")[0];
    if (path === "/api/media/frame") return STILL;
    if (path === "/api/media/full") return server.connected && !server.gap ? ORIGINAL : null;
    if (path !== "/api/media/view" || server.noPreview || !((server.connected && !server.gap) || server.viewCached)) return null;
    server.viewCached = true;
    return PREVIEW;
  },
};
async function api(method, url) {
  server.requests.push(`${method} ${url}`);
  const [path, search] = url.split("?");
  const params = new URLSearchParams(search);
  const fail = (code) => { throw new ApiError(code, 409, code); };
  if (path === "/api/media/sources") return server.sources();
  if (path === "/api/media/frames/job") return { job: null };
  if (path === "/api/media/frames") {
    if (server.hold) await new Promise((resolve) => (server.release = resolve));
    if (!server.connected) fail(server.framesError);
    if (server.gap) fail(server.gap);
    const frames = [0, 1, 2, 3, 4, 5].map((i) => `/api/media/frame?${new URLSearchParams({ source: params.get("source"), path: params.get("path"), i })}`);
    return { path: params.get("path"), available: true, count: 6, needs_transfer: false, size: null, estimated_seconds: null, duration: 30, frames };
  }
  if (path === "/api/media/play") {
    if (!server.connected && !server.playable) fail("source_disconnected");
    return { path: params.get("path"), ready: true, needs_transfer: false, size: 5, estimated_seconds: null };
  }
  if (path === "/api/media/view") {
    if (!server.picture(url)) fail(server.noPreview ? "no_preview" : server.gap ?? "not_cached");
    return null;
  }
  throw new Error(`not expected: ${method} ${url}`);
}
globalThis.fetch = async (url) => {
  server.requests.push(`FETCH ${url}`);
  const ok = server.connected && !server.gap;
  return { ok, status: ok ? 200 : 409, json: async () => ({ detail: { code: server.gap ?? "source_disconnected" } }), blob: async () => ({}) };
};

// ---- a clock for the pauses of media.js: they pass only in wait()
const realTimeout = globalThis.setTimeout, timers = new Map();
let now = 0, timerId = 0;
globalThis.setTimeout = (fn, ms = 0, ...args) => {
  if (!ms) return realTimeout(fn, 0, ...args);
  timers.set(++timerId, { at: now + ms, fn, args });
  return timerId;
};
globalThis.clearTimeout = (id) => { timers.delete(id); };
async function wait(ms) {
  const end = now + ms;
  for (;;) {
    const [id, timer] = [...timers].sort((a, b) => a[1].at - b[1].at)[0] ?? [];
    if (!timer || timer.at > end) break;
    timers.delete(id);
    now = timer.at;
    timer.fn(...timer.args);
    await flush();
  }
  now = end;
}

/** Lets every answer arrive and the "browser" load the pictures that were asked for. */
async function flush() {
  for (let round = 0; round < 8; round++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (const img of [...pending]) {
      pending.delete(img);
      if (!img.src) continue;
      server.requests.push(`IMG ${img.src}`);
      const size = server.picture(img.src);
      [img.naturalWidth, img.naturalHeight] = size ? [size.w, size.h] : [0, 0];
      img.fire(size ? "load" : "error");
    }
  }
}

// ---- the rest of media.js that the details use
const basket = { has: () => false, add() {}, remove() {} };
const basketKey = (source, path) => `${source}\u0000${path}`;
const dateCell = () => "1.1.2026", dateHint = () => "", recordingText = () => "";
const syncSelected = () => {}, setBasketOpen = () => {};
const renderSources = () => {}, renderCrumbs = () => {}, syncTitle = () => {}, updateIndexBox = () => {}, updatePreviewBox = () => {};
const syncOffline = () => {}, renderBasketViews = () => {}, sourcesChanged = () => {};
"""

TAIL = r"""
// ---- the media area
const view = el("main");
const state = { sources: [], sourcesJson: "", sourceId: "s", path: "DCIM", selected: null, folder: null, previews: null };
let detailsSeq = 0, watchedSeq = 0, retryCounter = 0;
const shell = { root: { isConnected: true }, collect: { hidden: false }, details: el("aside", { class: "m-col m-details", hidden: true }), tiles: new Map(), watching: null };
shell.lightbox = buildLightbox();
document.body.append(view, shell.details, shell.lightbox.dialog);

const file = (name, kind) => {
  const entry = { source: "s", path: `DCIM/${name}`, name, size: 5, kind, sourceName: "Karte" };
  return { key: basketKey("s", entry.path), entry, file: { name, kind, size: 5, duration: null }, folderPath: "DCIM" };
};
const openFile = async (ref) => { openDetails(ref, null); await flush(); };
const plug = async (connected) => { server.connected = connected; await loadSources(); await flush(); };
const since = (mark, what) => server.requests.slice(mark).filter((request) => request.includes(what));
const mediaBox = () => shell.details.querySelector(".m-details-media");
"""


def page() -> str:
    """media.js and player.js as far as the details need them, in the page above."""
    helpers = [function(name) for name in ("sourceById", "errorText", "runError", "clock", "query", "loadSources")]
    consts = [constant(name) for name in ("FRAME_COUNT", "ERROR_TEXTS")] + [re.search(r"^const running = .*\n", MEDIA_JS, re.MULTILINE).group(0)]
    consts.append(constant("TEMPORARY_ERRORS"))
    return "\n".join([
        PAGE, module(ZOOM_RULES_JS), module(PLAYER_RULES_JS), module(PLAYER_JS), *consts, *helpers,
        part("details", "basket column"), TAIL,
    ])


def run(steps: str):
    return js(f"{page()}\n(async () => {{\n{steps}\n}})().catch((err) => {{ console.error(err.stack); process.exit(1); }});")


# ---------------------------------------------------------------- the stills
@pytest.mark.parametrize("code", ["not_cached", "source_disconnected", "device_error"])
def test_stills_come_by_themselves_once_the_source_is_back(code):
    seen = run(f"""
        server.framesError = "{code}";
        await plug(false);
        await openFile(file("a.mp4", "video"));
        const before = mediaBox().querySelector(".m-status-note").textContent;
        let mark = server.requests.length;
        await plug(true);
        const asked = since(mark, "GET /api/media/frames?").length;
        const stills = mediaBox().querySelectorAll("img").length;
        mark = server.requests.length;
        await loadSources(true); await flush(); // the same list once more
        done({{ before, asked, stills, again: since(mark, "/api/media/frames?").length }});""")
    assert seen == {"before": {"not_cached": "mNotCached", "source_disconnected": "mDisconnectedLong", "device_error": "mDeviceError"}[code],
                    "asked": 1, "stills": 6, "again": 0}


@pytest.mark.parametrize("code, text", [
    ("no_preview", "mNoFrames"), ("file_missing", "mFileMissing"), ("index_outdated", "mIndexOutdated"),
    ("ffmpeg_missing", "mFfmpegMissing"), ("device_busy", "mDeviceBusy"),
])
def test_stills_that_failed_for_another_reason_stay_as_they_are(code, text):
    seen = run(f"""
        server.framesError = "{code}";
        await plug(false);
        await openFile(file("a.mp4", "video"));
        const before = mediaBox().textContent;
        const mark = server.requests.length;
        server.framesError = "x"; // would be another text
        await plug(true);
        done({{ before, after: mediaBox().textContent, asked: since(mark, "/api/media/frames").length }});""")
    assert seen["before"].startswith(text) and seen["after"] == seen["before"] and seen["asked"] == 0


def test_stills_are_asked_for_once_also_if_the_source_comes_back_twice_meanwhile():
    seen = run("""
        await plug(false);
        await openFile(file("a.mp4", "video"));
        const mark = server.requests.length;
        server.hold = true;
        await plug(true); // the stills are on their way ...
        await plug(false); await plug(true); // ... and the source goes and comes back meanwhile
        const meanwhile = mediaBox().textContent;
        server.hold = false;
        server.release?.(); await flush();
        done({ asked: since(mark, "/api/media/frames?").length, meanwhile, stills: mediaBox().querySelectorAll("img").length });""")
    assert seen == {"asked": 1, "meanwhile": "mFramesLoading", "stills": 6}


def test_stills_shown_meanwhile_are_not_asked_for_again():
    seen = run("""
        server.framesError = "device_error";
        await plug(false);
        await openFile(file("a.mp4", "video"));
        server.connected = true; // before the list of sources says so
        mediaBox().querySelector("button").fire("click"); await flush(); // "Erneut versuchen"
        const stills = mediaBox().querySelectorAll("img");
        const mark = server.requests.length;
        await plug(true); // now the list says so, too
        const now = mediaBox().querySelectorAll("img");
        done({ stills: stills.length, same: now.length === stills.length && now.every((img, i) => img === stills[i]),
               asked: since(mark, "/api/media/frames").length });""")
    assert seen == {"stills": 6, "same": True, "asked": 0}


def test_the_focus_stays_in_the_details_when_the_button_to_try_again_goes():
    seen = run("""
        server.framesError = "device_error";
        await plug(false);
        await openFile(file("a.mp4", "video"));
        mediaBox().querySelector("button").focus(); // "Erneut versuchen"
        await plug(true);
        done({ stills: mediaBox().querySelectorAll("img").length, focus: document.activeElement.id });""")
    assert seen == {"stills": 6, "focus": "m-details-title"}


# ---------------------------------------------------------------- the picture and the enlarged view
def test_the_picture_comes_by_itself_once_the_source_is_back():
    seen = run("""
        await plug(false);
        await openFile(file("b.jpg", "image"));
        const box = mediaBox();
        const shown = () => [box.querySelector("img").hidden, box.querySelector(".m-zoomable").disabled, box.querySelector(".m-status-note").hidden];
        const before = shown();
        const mark = server.requests.length;
        await plug(true);
        done({ before, after: shown(), asked: since(mark, "IMG /api/media/view?").length });""")
    assert seen == {"before": [True, True, False], "after": [False, False, True], "asked": 1}


def test_a_picture_without_a_preview_stays_as_it_is():
    seen = run("""
        server.noPreview = true;
        await plug(false);
        await openFile(file("b.jpg", "image"));
        const box = mediaBox();
        const shown = () => [box.querySelector("img").hidden, box.querySelector(".m-zoomable").disabled, box.querySelector(".m-status-note").hidden];
        const before = shown();
        await plug(true);
        done({ before, after: shown() });""")
    assert seen == {"before": [True, True, False], "after": [True, True, False]}


def test_the_original_comes_into_the_open_zoom_once_the_source_is_back():
    seen = run("""
        await plug(true);
        await openFile(file("b.jpg", "image")); // the preview is in the cache now
        await plug(false);
        mediaBox().querySelector(".m-zoomable").fire("click"); await flush();
        const dialog = shell.lightbox.dialog, pic = dialog.querySelector(".m-lb-pic");
        dialog.fire("keydown", { key: "+" }); await flush(); // zoomed: the original is missing
        const note = () => dialog.querySelector(".m-lb-note").textContent;
        const before = [note(), pic.style.transform], focused = document.activeElement;
        let mark = server.requests.length;
        await plug(true);
        const after = [note(), pic.style.transform, since(mark, "FETCH /api/media/full?").length, pic.querySelector("img").src.split("?")[0]];
        mark = server.requests.length;
        await plug(false); await plug(true); // the original is there: nothing more to do
        const again = [note(), pic.style.transform, since(mark, "FETCH").length];
        done({ before, after, again, open: dialog.open, focus: document.activeElement === focused });""")
    zoom = seen["before"][1]
    assert seen["before"][0] == "mOriginalMissing" and "scale(1.25)" in zoom
    assert seen["after"] == ["mOriginalShown", zoom, 1, "/api/media/full"]  # the same part, as large as before
    assert seen["again"] == ["mOriginalShown", zoom, 0]
    assert seen["open"] is True and seen["focus"] is True


def test_an_open_zoom_of_a_still_stays_as_it_is():
    seen = run("""
        await plug(true);
        await openFile(file("a.mp4", "video"));
        mediaBox().querySelector(".m-zoomable").fire("click"); await flush();
        const dialog = shell.lightbox.dialog, pic = dialog.querySelector(".m-lb-pic"), preview = pic.querySelector("img");
        dialog.fire("keydown", { key: "+" }); dialog.fire("keydown", { key: "+" });
        const look = () => [pic.style.transform, pic.querySelector("img") === preview, preview.src, dialog.open];
        const before = look(), focused = document.activeElement;
        const mark = server.requests.length;
        await plug(false); await plug(true);
        const asked = server.requests.slice(mark).filter((r) => !r.startsWith("GET /api/media/sources") && !r.startsWith("GET /api/media/play?"));
        done({ before, after: look(), focus: document.activeElement === focused, asked });""")
    assert seen["after"] == seen["before"] and "scale(" in seen["before"][0] and seen["before"][3] is True
    assert seen["focus"] is True and seen["asked"] == []


# ---------------------------------------------------------------- a phone that is not ready right after it was plugged in
@pytest.mark.parametrize("code", ["not_cached", "source_disconnected", "device_error", "device_busy", "file_missing"])
def test_the_picture_comes_also_if_the_phone_takes_a_while_after_it_was_plugged_in(code):
    """The S25 Ultra on 29.12.2026: connected, gone and connected again within 7 s; the list of sources missed that."""
    seen = run(f"""
        await plug(false);
        await openFile(file("b.jpg", "image"));
        const shown = () => !mediaBox().querySelector("img").hidden && mediaBox().querySelector(".m-status-note").hidden;
        server.gap = "{code}";
        await plug(true);
        await wait(7000);
        const during = shown();
        server.gap = null;
        await wait(20000);
        const after = shown();
        const mark = server.requests.length;
        await wait(600000);
        done({{ during, after, later: server.requests.length - mark }});""")
    assert seen == {"during": False, "after": True, "later": 0}


def test_the_stills_come_also_if_the_phone_takes_a_while_after_it_was_plugged_in():
    seen = run("""
        await plug(false);
        await openFile(file("a.mp4", "video"));
        server.gap = "not_cached";
        await plug(true);
        await wait(7000);
        const during = mediaBox().querySelectorAll("img").length;
        server.gap = null;
        await wait(20000);
        done({ during, after: mediaBox().querySelectorAll("img").length });""")
    assert seen == {"during": 0, "after": 6}


def test_the_original_comes_also_if_the_phone_takes_a_while_after_it_was_plugged_in():
    seen = run("""
        await plug(true);
        await openFile(file("b.jpg", "image"));
        await plug(false);
        mediaBox().querySelector(".m-zoomable").fire("click"); await flush();
        const dialog = shell.lightbox.dialog;
        dialog.fire("keydown", { key: "+" }); await flush();
        const note = () => dialog.querySelector(".m-lb-note").textContent;
        server.gap = "source_disconnected";
        await plug(true);
        await wait(7000);
        const during = note();
        server.gap = null;
        await wait(20000);
        done({ during, after: note() });""")
    assert seen == {"during": "mOriginalMissing", "after": "mOriginalShown"}


def test_a_phone_that_never_gets_ready_is_not_asked_for_ever():
    seen = run("""
        await plug(false);
        await openFile(file("b.jpg", "image"));
        server.gap = "device_error";
        const mark = server.requests.length;
        await plug(true);
        await wait(600000);
        done({ asked: since(mark, "/api/media/view?").length, timers: timers.size });""")
    assert seen == {"asked": 5, "timers": 0}  # at once and after each of the four pauses


def test_a_picture_without_a_preview_is_asked_for_once():
    seen = run("""
        server.noPreview = true;
        await plug(false);
        await openFile(file("b.jpg", "image"));
        const mark = server.requests.length;
        await plug(true);
        await wait(600000);
        done(since(mark, "/api/media/view?").length);""")
    assert seen == 1


@pytest.mark.parametrize("meanwhile", ["closeDetails();", 'await openFile(file("c.jpg", "image"));', "await plug(false);"])
def test_nothing_more_is_asked_for_a_picture_that_is_left_or_unplugged_again(meanwhile):
    seen = run(f"""
        await plug(false);
        await openFile(file("b.jpg", "image"));
        server.gap = "device_error";
        await plug(true);
        {meanwhile}
        const mark = server.requests.length;
        await wait(600000);
        done(since(mark, "b.jpg"));""")
    assert seen == []


# ---------------------------------------------------------------- the video
def test_the_buttons_of_a_video_are_usable_once_the_source_is_back():
    seen = run("""
        await plug(false);
        await openFile(file("a.mp4", "video"));
        const look = () => [shell.details.querySelector(".m-play-note").textContent,
          shell.details.querySelectorAll("button[aria-describedby=m-play-note]").map((b) => b.disabled)];
        const before = look();
        const mark = server.requests.length;
        await plug(true);
        done({ before, after: look(), asked: since(mark, "/api/media/play?").length });""")
    assert seen == {"before": ["mDisconnectedLong", [True, True]], "after": ["", [False, False]], "asked": 1}


def test_a_video_that_plays_is_not_disturbed():
    seen = run("""
        await plug(false);
        await openFile(file("a.mp4", "video")); // stills: not stored; the buttons: not connected
        server.playable = true; // the server has the drive back before the list of sources says so
        shell.watching.retry(); await flush(); // as the poll does
        const play = shell.details.querySelector("button[aria-describedby=m-play-note]");
        play.fire("click"); await flush();
        const dialog = document.body.querySelector("dialog.m-player"), video = dialog.querySelector("video");
        const src = video.src;
        await plug(true);
        done({
          playing: [dialog.open, dialog.querySelector("video") === video, video.isConnected, video.src === src, video.loads, video.playing],
          focus: document.activeElement === video, opener: play.isConnected, stills: mediaBox().querySelectorAll("img").length,
        });""")
    assert seen == {"playing": [True, True, True, True, 0, True], "focus": True, "opener": True, "stills": 6}


# ---------------------------------------------------------------- other details by now
@pytest.mark.parametrize("first, then", [("a.mp4", "b.jpg"), ("a.jpg", "b.mp4"), ("a.jpg", "b.jpg"), ("a.mp4", "b.mp4")])
def test_nothing_of_other_details_is_asked_for(first, then):
    kind = lambda name: "video" if name.endswith(".mp4") else "image"  # noqa: E731
    seen = run(f"""
        await plug(false);
        await openFile(file("{first}", "{kind(first)}")); // waits for its source
        const old = mediaBox(), before = old.textContent;
        await openFile(file("{then}", "{kind(then)}")); // so does this one
        const mark = server.requests.length;
        await plug(true);
        done({{ old: old.textContent === before, first: since(mark, "{first}"), then: since(mark, "{then}").length > 0,
               shown: mediaBox().querySelectorAll("img").every((img) => !img.hidden) && mediaBox().querySelectorAll("img").length > 0 }});""")
    assert seen == {"old": True, "first": [], "then": True, "shown": True}


def test_nothing_is_asked_for_after_the_details_were_closed():
    seen = run("""
        await plug(false);
        await openFile(file("a.mp4", "video"));
        closeDetails();
        const mark = server.requests.length;
        await plug(true);
        done(server.requests.slice(mark).filter((r) => !r.startsWith("GET /api/media/sources")));""")
    assert seen == []
