"""Where the focus goes by keyboard: after switching the language, in the tabs of a folder, and when the button that
was used goes away or is switched off.

The parts run as they are in app.js and media.js, by node, in a small DOM of their own that keeps the focus as the
browser does in the end: what is removed, hidden or switched off has lost it to <body>, and focus() does nothing on
such an element or on one that cannot have the focus.
"""

from .test_layout_ui import function as media_function
from .test_layout_ui import js
from .test_source_back_ui import part
from .test_start_ui import APP_JS, function


def section(start: str, end: str) -> str:
    """Everything of app.js from one heading of a part up to the next one named."""
    begin = APP_JS.index(f"// ------------------------------------------------------------------ {start}\n")
    return APP_JS[begin:APP_JS.index(f"// ------------------------------------------------------------------ {end}\n", begin)]


PAGE = r"""
let active = null, moves = 0; // moves: how often the focus came to an element (a screen reader says each time where it is)
class Text {
  constructor(data) { this.data = data; this.parentNode = null; }
  get textContent() { return this.data; }
}
const FOCUSABLE = ["button", "input", "select", "textarea"];
/** Takes ``node`` out of its parent; what had the focus in it has lost it, also when it is put back at once. */
const take = (node) => {
  if (node instanceof Element && node.contains(active)) active = null;
  node.parentNode.childNodes.splice(node.parentNode.childNodes.indexOf(node), 1);
  node.parentNode = null;
};
/** One part of a selector without combinators: tag, classes, [attr] and [attr="value"]. */
const one = (node, part) => {
  const found = part.match(/^([a-z0-9]*)((?:\.[\w-]+)*)((?:\[[\w-]+(?:="[^"]*")?\])*)$/);
  if (!found) throw new Error(`selector not known here: ${part}`);
  const [, tag, classes, attrs] = found;
  if (tag && node.tag !== tag) return false;
  if (classes.split(".").filter(Boolean).some((name) => !node.classList.contains(name))) return false;
  return [...attrs.matchAll(/\[([\w-]+)(?:="([^"]*)")?\]/g)].every(([, name, value]) => (value === undefined ? name in node.attrs : node.attrs[name] === value));
};
class Element {
  constructor(tag) {
    Object.assign(this, { tag, className: "", attrs: {}, dataset: {}, childNodes: [], parentNode: null, hidden: false, disabled: false, listeners: {}, style: {} });
  }
  setAttribute(name, value) {
    if (name === "hidden" || name === "disabled") this[name] = true;
    else this.attrs[name] = String(value);
    if (name.startsWith("data-")) this.dataset[name.slice(5).replace(/-(.)/g, (_, c) => c.toUpperCase())] = String(value);
  }
  getAttribute(name) { return this.attrs[name] ?? null; }
  removeAttribute(name) {
    if (name === "hidden" || name === "disabled") this[name] = false;
    else delete this.attrs[name];
  }
  get id() { return this.attrs.id ?? ""; }
  get classList() {
    const names = () => this.className.split(" ").filter(Boolean);
    return {
      contains: (name) => names().includes(name),
      toggle: (name, on = !names().includes(name)) => ((this.className = [...names().filter((n) => n !== name), ...(on ? [name] : [])].join(" ")), on),
    };
  }
  get children() { return this.childNodes.filter((node) => node instanceof Element); }
  get firstChild() { return this.childNodes[0] ?? null; }
  get textContent() { return this.childNodes.map((node) => node.textContent).join(""); }
  set textContent(text) { this.replaceChildren(...(text == null || text === "" ? [] : [String(text)])); }
  append(...nodes) {
    for (let node of nodes) {
      if (!(node instanceof Element || node instanceof Text)) node = new Text(String(node));
      if (node.parentNode) take(node);
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }
  replaceChildren(...nodes) {
    for (const node of [...this.childNodes]) take(node);
    this.append(...nodes);
  }
  replaceWith(node) {
    const parent = this.parentNode, at = parent.childNodes.indexOf(this);
    take(this);
    if (node.parentNode) take(node);
    parent.childNodes.splice(at, 0, node);
    node.parentNode = parent;
  }
  contains(other) {
    for (let node = other; node; node = node.parentNode) if (node === this) return true;
    return false;
  }
  get isConnected() { return document.body.contains(this); }
  /** On the page and not hidden: only then it has a box. */
  get shown() {
    for (let node = this; node; node = node.parentNode) if (node.hidden) return false;
    return this.isConnected;
  }
  get focusable() {
    return this.shown && !this.disabled && (FOCUSABLE.includes(this.tag) || (this.tag === "a" && "href" in this.attrs) || "tabindex" in this.attrs);
  }
  getClientRects() { return this.shown ? [{}] : []; }
  focus() {
    if (!this.focusable || active === this) return;
    active = this;
    moves += 1;
  }
  addEventListener(type, listener) { (this.listeners[type] ??= []).push(listener); }
  matches(selector) {
    return selector.split(",").some((alternative) => {
      const parts = alternative.trim().split(/\s+/);
      if (!one(this, parts.at(-1))) return false;
      let i = parts.length - 2;
      for (let node = this.parentNode; node && i >= 0; node = node.parentNode) if (one(node, parts[i])) i -= 1;
      return i < 0;
    });
  }
  closest(selector) {
    for (let node = this; node instanceof Element; node = node.parentNode) if (node.matches(selector)) return node;
    return null;
  }
  querySelectorAll(selector) {
    const found = [];
    const walk = (node) => node.children.forEach((child) => { if (child.matches(selector)) found.push(child); walk(child); });
    walk(this);
    return found;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
}
const document = {
  body: new Element("body"),
  title: "",
  get activeElement() { return active?.focusable ? active : document.body; },
  querySelectorAll: (selector) => document.body.querySelectorAll(selector),
};
const el = (tag, attrs = {}, ...children) => { // as in ui.js
  const node = new Element(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value == null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "style") Object.assign(node.style, value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) if (child != null && child !== false) node.append(child);
  return node;
};
const icon = () => el("span", { class: "icon", "aria-hidden": "true" });
const t = (key) => key;
const formatSize = String, formatNumber = String, formatPercent = String, formatDuration = String, formatTime = String;
const showToast = () => {}, showCrumbs = () => {}, reveal = () => {};
const copy = (value) => JSON.parse(JSON.stringify(value));
const view = el("main", { id: "view", tabindex: "-1" });
document.body.append(view);
const setView = (...children) => view.replaceChildren(...children.filter((child) => child != null && child !== false)); // as in app.js
// Timers run when the test says so.
const timers = new Map();
let timerIds = 0;
const setTimeout = (callback) => (timers.set(++timerIds, callback), timerIds);
const clearTimeout = (id) => timers.delete(id);
const settle = () => new Promise((resolve) => setImmediate(resolve));
const tick = async () => {
  const due = [...timers.values()];
  timers.clear();
  due.forEach((callback) => callback());
  await settle();
};
const click = async (node) => {
  for (const listener of node.listeners.click ?? []) listener({ type: "click", target: node, currentTarget: node });
  await settle();
};
/** A key pressed on ``node``: the event goes up to the page; says whether its default was prevented. */
const press = (node, key, more = {}) => {
  const event = { type: "keydown", key, target: node, altKey: false, ctrlKey: false, metaKey: false, shiftKey: false, ...more, defaultPrevented: false };
  event.preventDefault = () => (event.defaultPrevented = true);
  for (let at = node; at; at = at.parentNode) for (const listener of at.listeners?.keydown ?? []) listener({ ...event, currentTarget: at, preventDefault: event.preventDefault });
  return event.defaultPrevented;
};
/** What has the focus: its id, or its tag and text. */
const holder = () => {
  const node = document.activeElement;
  if (node === document.body) return "body";
  return node.id ? `#${node.id}` : `${node.tag}${node.textContent ? ` ${node.textContent}` : ""}`;
};
"""


# ---------------------------------------------------------------- language
def test_the_focus_stays_on_the_language_button_that_was_used():
    """The page is built again in the other language and keeps its place; a real change of the page still focuses it."""
    seen = js(PAGE + r"""
        const de = el("button", { type: "button", "data-lang": "de" }, "DE"), en = el("button", { type: "button", "data-lang": "en" }, "EN");
        document.body.append(el("header", {}, el("div", { class: "lang" }, de, en)));
        let lang = "de", renderToken = 0;
        const getLang = () => lang, setLang = (to) => (lang = to), location = { hash: "#/" }, syncNav = () => {}, driveCard = null, driveSpace = null;
        // the media area is built anew in the other language, and then gives the focus to the page (see buildShell)
        const renderMedia = () => view.focus(), renderDrives = () => {}, renderFolder = () => {}, renderPhone = () => {}, renderDuplicates = () => {};
        """ + function(APP_JS, "route") + function(APP_JS, "initLanguage") + r"""
        initLanguage();
        const seen = [];
        for (const hash of ["#/", "#/folder/C%3A%5C", "#/phone/mtp-1/", "#/duplicates", "#/media", "#/media/distribute"]) {
          location.hash = hash;
          en.focus();
          route(); // the page is changed, e.g. by a link
          const opened = holder();
          en.focus();
          await click(en);
          const english = [holder(), lang, en.getAttribute("aria-pressed")];
          de.focus();
          await click(de);
          seen.push([hash, opened, english, [holder(), lang, de.getAttribute("aria-pressed")]]);
        }
        done(seen);""")
    assert seen == [[hash, "#view", ["button EN", "en", "true"], ["button DE", "de", "true"]]
                    for hash in ("#/", "#/folder/C%3A%5C", "#/phone/mtp-1/", "#/duplicates", "#/media", "#/media/distribute")]


# ---------------------------------------------------------------- tabs
def test_the_arrow_keys_choose_the_tab_of_a_folder():
    """As in the ARIA pattern for tabs: arrows (round), Home and End choose a tab and focus it; Tab reaches the chosen one."""
    seen = js(PAGE + r"""
        const ui = { tab: "contents" }, renderToken = 1, drawn = [];
        const drawTreemap = () => {}, renderContents = () => drawn.push("contents"), renderLargest = () => drawn.push("largest");
        const place = { href: (path) => path, canReveal: () => false, rescan: () => {}, texts: { unreadable: "unreadable" } };
        """ + function(APP_JS, "showFolder") + r"""
        showFolder({ name: "x", path: "C:\\x", parent: "C:\\", size: 1, files: 1, dirs: 0, errors: 0, hidden: 0, entries: [] }, 1, place);
        const [contents, largest] = view.querySelectorAll('[role="tab"]');
        const look = () => [holder(), ui.tab, contents.getAttribute("aria-selected"), largest.getAttribute("aria-selected"),
                            contents.getAttribute("tabindex"), largest.getAttribute("tabindex"), drawn.splice(0).join()];
        const seen = [["start", null, ...look()]];
        contents.focus();
        for (const key of ["ArrowRight", "ArrowRight", "ArrowLeft", "ArrowLeft", "Home", "End", "End"]) seen.push([key, press(document.activeElement, key), ...look()]);
        // other keys, and those with Alt or Ctrl (Alt+Left is "back" in the browser), are left to the browser
        for (const [key, more] of [["ArrowDown", {}], ["Enter", {}], [" ", {}], ["ArrowLeft", { altKey: true }], ["Home", { ctrlKey: true }]]) {
          seen.push([key, press(document.activeElement, key, more), ...look()]);
        }
        contents.focus();
        await click(contents); // the mouse, or Enter
        seen.push(["click", null, ...look()]);
        done(seen);""")
    contents = ["#tab-contents", "contents", "true", "false", "0", "-1"]
    largest = ["#tab-largest", "largest", "false", "true", "-1", "0"]
    assert seen == [
        ["start", None, "body", "contents", "true", "false", "0", "-1", "contents"],
        ["ArrowRight", True, *largest, "largest"],
        ["ArrowRight", True, *contents, "contents"],
        ["ArrowLeft", True, *largest, "largest"],
        ["ArrowLeft", True, *contents, "contents"],
        ["Home", True, *contents, ""],  # chosen already: not drawn again
        ["End", True, *largest, "largest"],
        ["End", True, *largest, ""],
        ["ArrowDown", False, *largest, ""],
        ["Enter", False, *largest, ""],
        [" ", False, *largest, ""],
        ["ArrowLeft", False, *largest, ""],
        ["Home", False, *largest, ""],
        ["click", None, *contents, "contents"],
    ]


# ---------------------------------------------------------------- scanning all drives
DRIVES = PAGE + r"""
    let renderToken = 0;
    const server = { batch: null };
    const RUNNING = { state: "running", roots: ["C:\\", "D:\\"], position: 0, failed: [], current: { progress: { dirs: 5, bytes: 10 } } };
    const api = async (method, url) => {
      if (url === "/api/settings") return { scan_on_start: false };
      if (method === "POST" && url === "/api/scans/all") server.batch = { ...copy(RUNNING), started_at: Date.now() / 1000 };
      if (method === "DELETE" && url === "/api/scans/all") server.batch = { ...server.batch, state: "cancelled" };
      if (method !== "GET") return {};
      if (url === "/api/scans/all") return copy({ batch: server.batch, scanned: [], roots: ["C:\\", "D:\\"] });
      throw new Error(url);
    };
    """ + function(APP_JS, "rootsText") + function(APP_JS, "drivesHeader") + r"""
    const head = async () => {
      const section = drivesHeader(++renderToken, () => {});
      setView(section);
      await settle();
      return [section, section.querySelector(".btn.primary"), section.querySelector(".index-line")];
    };
"""


def test_the_focus_goes_from_scan_all_to_cancel_and_to_the_result():
    """"Alle scannen" is switched off while the scan runs, "Abbrechen" stays while it runs and goes with its end."""
    seen = js(DRIVES + r"""
        const seen = [];
        for (const end of ["cancelled", "done"]) {
          server.batch = null;
          const [, start, line] = await head();
          start.focus();
          await click(start);
          const cancel = document.activeElement, before = moves;
          seen.push(holder());
          await tick(); // the next look while the scan runs
          seen.push(holder(), document.activeElement === cancel, moves - before);
          if (end === "cancelled") await click(line.querySelector("button"));
          else server.batch.state = "done";
          await tick();
          seen.push(holder(), line.textContent);
        }
        done(seen);""")
    assert seen == ["button cancel", "button cancel", True, 0, "span scanAllCancelled", "scanAllCancelled",
                    "button cancel", "button cancel", True, 0, "span scanAllDone", "scanAllDone"]


def test_the_end_of_scan_all_gives_the_focus_to_its_result_not_to_scan_all():
    """Cancelled or done with the focus on "Abbrechen": the focus goes to the text of the line, not to "Alle scannen",
    where one Enter more, or the key held down, would start the scan again. Enter or a click there starts nothing."""
    seen = js(DRIVES + r"""
        const seen = [];
        for (const end of ["cancelled", "done"]) {
          server.batch = null;
          const [, start, line] = await head();
          start.focus();
          await click(start);
          if (end === "cancelled") await click(document.activeElement);
          else server.batch.state = "done";
          await tick();
          const focused = document.activeElement;
          seen.push([end, holder(), focused.getAttribute("tabindex"), line.contains(focused)]);
          press(focused, "Enter"); // one Enter more; a button would be clicked by it
          await click(focused);
          await tick();
          seen.push(server.batch.state);
        }
        done(seen);""")
    assert seen == [["cancelled", "span scanAllCancelled", "-1", True], "cancelled",
                    ["done", "span scanAllDone", "-1", True], "done"]


def test_a_focus_elsewhere_stays_while_all_drives_are_scanned():
    seen = js(DRIVES + r"""
        server.batch = { ...copy(RUNNING), started_at: Date.now() / 1000 }; // e.g. at the start of the program
        const [section, start, line] = await head(), toggle = section.querySelector("input");
        const seen = [];
        for (const node of [toggle, view]) {
          node.focus();
          await tick();
          seen.push(holder());
        }
        server.batch.state = "cancelled"; // in another window
        await tick();
        seen.push(holder(), line.textContent);
        done(seen);""")
    assert seen == ["#scan-on-start", "#view", "#view", "scanAllCancelled"]


# ---------------------------------------------------------------- the search index
SEARCH = PAGE + r"""
    let renderToken = 0;
    const ui = { query: "", searchKind: "all" }, SEARCH_LIMIT = 200, resultRow = () => el("li");
    const fill = (node, ...children) => node.replaceChildren(...children.flat().filter((child) => child != null && child !== false));
    const server = { index: { entries: 1100, roots: ["C:\\"], created_at: 1766500000, errors: 0 }, build: null };
    const api = async (method, url) => {
      if (method === "POST" && url === "/api/index") server.build = { state: "running", roots: ["C:\\"], progress: { entries: 10, dirs: 2 }, started_at: Date.now() / 1000 };
      if (method === "DELETE" && url === "/api/index/build") server.build = { ...server.build, state: "cancelled" };
      if (method !== "GET") return {};
      if (url === "/api/index") return copy({ index: server.index, build: server.build, roots: ["C:\\"] });
      if (url.startsWith("/api/duplicates?")) return { state: "none" };
      throw new Error(url);
    };
    """ + function(APP_JS, "rootsText") + function(APP_JS, "searchPanel") + r"""
    const panel = async () => {
      const section = searchPanel(++renderToken);
      setView(section);
      await settle();
      return [section, section.querySelector(".index-line")];
    };
"""


def test_the_focus_stays_in_the_line_of_the_index():
    """From "Alles indexieren"/"Neu indexieren" to "Abbrechen", which stays while the index is built, and to the text."""
    seen = js(SEARCH + r"""
        const seen = [];
        for (const [index, end] of [[null, "cancelled"], [server.index, "done"]]) {
          server.index = index;
          server.build = null;
          const [, line] = await panel();
          line.querySelector("button").focus();
          seen.push(holder());
          await click(document.activeElement);
          const cancel = document.activeElement, before = moves;
          seen.push(holder());
          await tick();
          seen.push(holder(), document.activeElement === cancel, moves - before);
          if (end === "cancelled") await click(cancel);
          else server.build.state = "done", server.index = { entries: 1, roots: ["C:\\"], created_at: 1, errors: 0 };
          await tick();
          seen.push(holder());
        }
        done(seen);""")
    assert seen == ["button indexStart", "button cancel", "button cancel", True, 0, "span indexNone",
                    "button indexAgain", "button cancel", "button cancel", True, 0, "span indexInfo"]


def test_the_end_of_the_index_gives_the_focus_to_the_text_of_its_line():
    """Cancelled, done or failed with the focus on "Abbrechen": the focus goes to the text of the line, not to "Alles
    indexieren" or "Neu indexieren", where one Enter more would index all drives again. Enter or a click there starts
    nothing."""
    seen = js(SEARCH + r"""
        const seen = [];
        for (const end of ["cancelled", "done", "error"]) {
          server.build = null;
          const [, line] = await panel();
          line.querySelector("button").focus();
          await click(document.activeElement);
          if (end === "cancelled") await click(document.activeElement);
          else if (end === "done") server.build.state = "done";
          else Object.assign(server.build, { state: "error", error: "x" });
          await tick();
          const focused = document.activeElement;
          seen.push([end, holder(), focused.getAttribute("tabindex"), line.contains(focused)]);
          press(focused, "Enter"); // one Enter more; a button would be clicked by it
          await click(focused);
          await tick();
          seen.push(server.build.state);
        }
        done(seen);""")
    assert seen == [["cancelled", "span indexInfo", "-1", True], "cancelled", ["done", "span indexInfo", "-1", True], "done",
                    ["error", "span indexInfo", "-1", True], "error"]


def test_a_focus_elsewhere_stays_while_the_index_is_built():
    seen = js(SEARCH + r"""
        const [section, line] = await panel(), input = section.querySelector("input");
        line.querySelector("button").focus();
        await click(document.activeElement);
        input.focus();
        await tick();
        const seen = [holder()];
        server.build.state = "cancelled";
        await tick();
        seen.push(holder());
        done(seen);""")
    assert seen == ["input", "input"]


# ---------------------------------------------------------------- scanning a folder or a phone
SCAN = PAGE + r"""
    let renderToken = 0;
    const POLL_MS = 400, renderCrumbs = () => {};
    const server = { scan: null };
    const notScanned = () => Object.assign(new Error("not scanned"), { code: "not_scanned" });
    const start = () => (server.scan = { state: "running", root: "C:\\", progress: { dirs: 1, files: 2, bytes: 3, current: "C:\\x" }, started_at: 1 });
    const api = async (method, url) => {
      if (url.startsWith("/api/folder?")) return { scanned: false };
      if (url.startsWith("/api/phone-scans/mtp-1/folder?")) throw notScanned();
      if (["/api/scans", "/api/phone-scans/mtp-1"].includes(url) && method === "POST") return start(), {};
      if (["/api/scans/current", "/api/phone-scans/mtp-1"].includes(url) && method === "DELETE") return (server.scan.state = "cancelled"), {};
      if (url === "/api/scans/current") return copy(server.scan);
      if (url === "/api/phone-scans/mtp-1") return copy({ scan: server.scan });
      throw new Error(`${method} ${url}`);
    };
    """ + function(APP_JS, "folderHref") + function(APP_JS, "phoneHref") + function(APP_JS, "isInside") + function(APP_JS, "message")
SCAN += section("places", "router")


def test_the_focus_goes_from_cancel_to_the_message_when_a_scan_stops():
    """"Abbrechen" goes with the scan of a folder or a phone; a focus elsewhere stays where it is."""
    seen = js(SCAN + r"""
        const seen = [];
        for (const [name, open] of [["drive", () => renderFolder("C:\\x", ++renderToken)], ["phone", () => renderPhone("mtp-1", "", ++renderToken)]]) {
          for (const end of ["cancelled", "error"]) {
            for (const on of ["cancel", "page"]) {
              server.scan = null;
              open();
              await settle();
              const cancel = view.querySelector(".scan button");
              (on === "cancel" ? cancel : view).focus();
              if (end === "error") Object.assign(server.scan, { state: "error", error: "x" });
              else if (on === "cancel") await click(cancel);
              else server.scan.state = "cancelled"; // in another window
              await tick();
              seen.push([name, end, on, holder(), view.querySelector(".message").textContent]);
            }
          }
        }
        done(seen);""")
    said = {"cancelled": "cancelled", "error": "scanFailed"}
    after = {"drive": {"cancelled": "scanAgainbackToDrives", "error": "scanAgain"}, "phone": {"cancelled": "scanAgainbackToDrives", "error": "scanAgainbackToDrives"}}
    assert seen == [[name, end, on, f"p {said[end]}" if on == "cancel" else "#view", said[end] + after[name][end]]
                    for name in ("drive", "phone") for end in ("cancelled", "error") for on in ("cancel", "page")]


def test_the_end_of_a_scan_gives_the_focus_to_its_message_not_to_scan_again():
    """Cancelled or failed with the focus on "Abbrechen": the focus goes to the message, "Erneut scannen" comes after it
    with the next Tab. On "Erneut scannen" one Enter more would scan the folder or the phone again; Enter or a click on
    the message starts nothing."""
    seen = js(SCAN + r"""
        const seen = [];
        for (const [name, open] of [["drive", () => renderFolder("C:\\x", ++renderToken)], ["phone", () => renderPhone("mtp-1", "", ++renderToken)]]) {
          for (const end of ["cancelled", "error"]) {
            server.scan = null;
            open();
            await settle();
            const cancel = view.querySelector(".scan button");
            cancel.focus();
            if (end === "error") Object.assign(server.scan, { state: "error", error: "x" });
            else await click(cancel);
            await tick();
            const focused = document.activeElement;
            seen.push([name, end, holder(), focused.getAttribute("tabindex"), focused === view.querySelector(".message p")]);
            press(focused, "Enter"); // one Enter more; a button would be clicked by it
            await click(focused);
            await tick();
            seen.push(server.scan.state);
          }
        }
        done(seen);""")
    said = {"cancelled": "cancelled", "error": "scanFailed"}
    assert seen == [part for name in ("drive", "phone") for end in ("cancelled", "error")
                    for part in ([name, end, f"p {said[end]}", "-1", True], end)]


# ---------------------------------------------------------------- duplicates
DUPLICATES = PAGE + r"""
    let renderToken = 0;
    const ui = { dupQuery: "", dupKind: "all" };
    const groups = [1, 2].map((id) => ({ id, name: `f${id}.bin`, kind: "file", size: 10, wasted: 10, members: [`C:\\a\\f${id}.bin`, `C:\\b\\f${id}.bin`], verified: null }));
    const server = { verify: null };
    const api = async (method, url) => {
      if (url.startsWith("/api/duplicates?")) return copy({ state: "ready", min_size: 1, total_wasted: 20, total_groups: 2, truncated: false, matching: 2, groups });
      if (url === "/api/duplicates/verify" && method === "DELETE") return (server.verify.state = "cancelled"), {};
      if (url === "/api/duplicates/verify") return copy(server.verify);
      const verify = url.match(/^\/api\/duplicates\/(\d+)\/verify$/);
      if (verify && method === "POST") return (server.verify = { group: Number(verify[1]), state: "running", bytes_done: 5, bytes_total: 20 }), {};
      throw new Error(`${method} ${url}`);
    };
    const finish = (id) => {
      server.verify.state = "done";
      groups[id - 1].verified = { state: "identical", clusters: [groups[id - 1].members], missing: [], unreadable: [], hardlinked: [], verified_at: 1 };
    };
    const verifyOf = (id) => view.querySelector(`[data-group="${id}"] .dup-actions button`);
    const groupOf = (node) => node.closest?.("[data-group]")?.getAttribute("data-group") ?? null;
    """ + "".join(function(APP_JS, name) for name in ("levelClass", "bar", "parentOf", "folderHref", "message", "dupCard")) + "const DUP_PAGE = 50;\n" + function(APP_JS, "renderDuplicates")


def test_the_focus_goes_from_check_contents_to_cancel_and_to_the_checked_card():
    """"Inhalt prüfen" makes way for "Abbrechen", which stays while the check runs; the card comes back with its result."""
    seen = js(DUPLICATES + r"""
        await renderDuplicates(++renderToken);
        const seen = [];
        for (const [id, end] of [[1, "done"], [2, "cancelled"]]) {
          verifyOf(id).focus();
          const pressed = document.activeElement;
          await click(pressed);
          const cancel = document.activeElement, before = moves;
          seen.push([holder(), groupOf(cancel)]);
          await tick(); // the next look while it runs
          seen.push([document.activeElement === cancel, moves - before]);
          if (end === "done") finish(id);
          else await click(cancel);
          await tick();
          seen.push([holder(), groupOf(document.activeElement), document.activeElement === verifyOf(id), pressed.isConnected,
                     view.querySelector(`[data-group="${id}"] .verdict`)?.textContent ?? null]);
        }
        done(seen);""")
    assert seen == [
        ["button cancel", "1"], [True, 0], ["p verIdentical · 1", "1", False, False, "verIdentical · 1"],
        ["button cancel", "2"], [True, 0], ["div f2.bindupGroupFile · dupCopies", "2", False, False, None],
    ]


def test_the_end_of_a_check_gives_the_focus_to_its_result_not_to_check_contents():
    """Done, cancelled or failed with the focus on "Abbrechen": the focus goes to the verdict of the card, or to its name
    when it has none, not to "Inhalt prüfen", where one Enter more would read all copies again. Enter or a click there
    starts nothing."""
    seen = js(DUPLICATES + r"""
        await renderDuplicates(++renderToken);
        const seen = [];
        for (const [id, end] of [[1, "done"], [2, "cancelled"], [2, "error"], [1, "cancelled"]]) {
          verifyOf(id).focus();
          await click(verifyOf(id));
          if (end === "done") finish(id);
          else if (end === "cancelled") await click(document.activeElement);
          else Object.assign(server.verify, { state: "error", error: "x" });
          await tick();
          const focused = document.activeElement;
          seen.push([id, end, focused.tag, focused.className, focused.getAttribute("tabindex"), groupOf(focused)]);
          press(focused, "Enter"); // one Enter more; a button would be clicked by it
          await click(focused);
          await tick();
          seen.push(server.verify.state);
        }
        done(seen);""")
    assert seen == [
        [1, "done", "p", "verdict identical", "-1", "1"], "done",
        [2, "cancelled", "div", "dup-title", "-1", "2"], "cancelled",
        [2, "error", "div", "dup-title", "-1", "2"], "error",
        [1, "cancelled", "p", "verdict identical", "-1", "1"], "cancelled",  # the verdict of before stays on the card
    ]


def test_a_focus_elsewhere_stays_while_duplicates_are_checked():
    seen = js(DUPLICATES + r"""
        await renderDuplicates(++renderToken);
        const filter = view.querySelector("input");
        verifyOf(1).focus();
        await click(verifyOf(1));
        filter.focus();
        await tick();
        const seen = [holder()];
        finish(1);
        await tick();
        seen.push(holder());
        done(seen);""")
    assert seen == ["input", "input"]


# ---------------------------------------------------------------- "Weiter zum Verteilen"
MEDIA = PAGE + r"""
    const window = { scrollTo() {} };
    const getLang = () => "de";
    const state = { sourceId: null, path: "", dist: { view: null, small: false, focusTo: null }, basketEmpty: false };
    let shell = null, look = null;
    const showTransfer = (visible) => (shell.overview.hidden = !visible), renderBasket = () => {}, openFolder = () => {}, openSources = () => {};
    // what openDistribute does before it waits for the drives: the basket wide or narrow (via renderPickLists), and the focus
    // given back to a row of the tree when a folder was looked at before (focusIn)
    const openDistribute = (target) => {
      if (!target) state.dist.small = false;
      state.dist.view = target;
      syncBasketSmall();
      state.dist.focusTo?.focus();
    };
    """ + media_function("parseRoute") + media_function("syncBasketSmall") + part("entry", "sources").replace("export function", "function") + r"""
    const steps = ["collect", "distribute", "overview"].map((key) => ({ key, link: el("a", { class: "m-step", href: `#/media/${key}` }, key), count: el("span") }));
    const toDistribute = el("button", { class: "btn primary", type: "button" }, "mToDistribute");
    const collect = el("div", { class: "m-layout" }, el("aside", { class: "m-basket" }, toDistribute));
    const collapse = el("button", { class: "btn small", type: "button" }, "mDistCollapse");
    const lists = el("div", { class: "m-dist-lists" }, el("button", { class: "btn small", type: "button" }, "mDistPickAll"));
    const emptyBack = el("a", { class: "btn primary", href: "#/media" }, "mBackToCollect");
    const empty = el("div", { class: "m-dist-empty", hidden: true }, emptyBack);
    const big = el("section", { class: "m-col m-dist-basket" }, el("div", { class: "m-col-head" }, el("h1", {}, "mDistTitle"), collapse), empty, lists);
    const smallBack = el("a", { class: "btn m-dist-expand", href: "#/media", hidden: true }, "mStepCollect");
    const expand = el("button", { class: "btn m-dist-expand", type: "button" }, "1 ›");
    const smallPicked = el("span"), smallList = el("ul");
    const small = el("section", { class: "m-col m-dist-small", hidden: true }, smallBack, expand, smallPicked, smallList);
    const back = el("a", { class: "btn", href: "#/media" }, "mBackToCollect"), row = el("button", { type: "button" }, "row");
    const targets = el("aside", { class: "m-col m-dist-targets" }, el("select", { class: "input" }), el("ul", { class: "m-tree" }, el("li", {}, row)), el("div", {}, back));
    const distRoot = el("div", { class: "m-layout m-dist", hidden: true }, big, small, el("section", { class: "m-gallery", hidden: true }), targets);
    const overview = el("div", { class: "m-run", hidden: true });
    const root = el("div", { class: "media" }, el("nav", {}, steps.map((s) => s.link)), collect, distRoot, overview);
    view.append(root);
    shell = { root, lang: "de", steps, collect, overview, toDistribute,
              dist: { root: distRoot, big, small, collapse, lists, empty, expand, smallPicked, smallList, smallBack, backs: [back, emptyBack, smallBack] } };
"""


def test_the_focus_goes_from_on_to_distribute_to_the_first_control_of_step_2():
    """"Weiter zum Verteilen" goes with step 1; any other focus stays where it is."""
    seen = js(MEDIA + r"""
        const seen = [];
        const step = (rest, node) => {
          renderMedia("", null);
          if (node) node.focus();
          else active = null;
          renderMedia(rest, null);
          seen.push(holder());
        };
        step("/distribute", toDistribute);
        step("/distribute", steps[1].link); // the link of step 2 stays, and the focus with it
        step("/distribute", null);
        step("/overview", toDistribute); // e.g. by the address: nothing chosen for step 3 here
        state.dist.focusTo = row; // the row of the folder looked at before
        step("/distribute", toDistribute);
        done(seen);""")
    assert seen == ["button mDistCollapse", "a distribute", "body", "body", "button row"]
