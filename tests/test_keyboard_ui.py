"""Where the focus goes by keyboard: after switching the language, and in the tabs of a folder.

The parts run as they are in app.js, by node, in a small DOM of their own that keeps the focus as the browser does in
the end: what is removed, hidden or switched off has lost it to <body>, and focus() does nothing on such an element or
on one that cannot have the focus.
"""

from .test_layout_ui import js
from .test_start_ui import APP_JS, function


PAGE = r"""
let active = null;
class Text {
  constructor(data) { this.data = data; this.parentNode = null; }
  get textContent() { return this.data; }
}
const FOCUSABLE = ["button", "input", "select", "textarea"];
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
      if (node.parentNode) node.parentNode.childNodes.splice(node.parentNode.childNodes.indexOf(node), 1);
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }
  replaceChildren(...nodes) {
    for (const node of this.childNodes) node.parentNode = null;
    this.childNodes = [];
    this.append(...nodes);
  }
  replaceWith(node) {
    const parent = this.parentNode;
    if (node.parentNode) node.parentNode.childNodes.splice(node.parentNode.childNodes.indexOf(node), 1);
    parent.childNodes.splice(parent.childNodes.indexOf(this), 1, node);
    node.parentNode = parent;
    this.parentNode = null;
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
  focus() { if (this.focusable) active = this; }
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
