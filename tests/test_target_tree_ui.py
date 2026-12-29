"""The tree of target folders in step 2 with a folder of 28,596 subfolders, run by node in a small DOM of its own.

Nothing is left out: every subfolder gets its row, in the order of the listing, with its buttons (keyboard). But the
rows are not built in one go, which blocked the page for seconds; meanwhile stand-ins keep their place.
"""

from .test_layout_ui import js
from .test_ui_texts import MEDIA_JS

COUNT = 28_596


def part(start: str, end: str) -> str:
    return MEDIA_JS[MEDIA_JS.index(start):MEDIA_JS.index(end)]


TREE = part("// -- target folders", "// -- creating and renaming folders")
PICKED = part("/** The selection into everything that shows it", "// -- assigning")

# A DOM that knows what the tree needs; every element built costs a little time on the clock of the page.
DOM = """
    let clock = 0;
    const performance = { now: () => clock };
    const timers = [];
    const setTimeout = (fn) => timers.push(fn);
    class Element {
      constructor(tag) { this.tag = tag; this.className = ""; this.attrs = {}; this.childNodes = []; this.parentNode = null; this.hidden = false; this.text = "";
        this.style = { setProperty: (key, value) => (this.style[key] = value) }; }
      get dataset() { return { focus: this.attrs["data-focus"] }; }
      get textContent() { return this.text + this.childNodes.map((n) => (typeof n === "string" ? n : n.textContent)).join(""); }
      set textContent(value) { this.text = String(value); this.childNodes = []; }
      get offsetHeight() { return this.className.split(" ").includes("m-target-row") ? 30 : 0; }
      get isConnected() { let n = this; while (n.parentNode) n = n.parentNode; return n === root; }
      setAttribute(key, value) { this.attrs[key] = String(value); }
      addEventListener() {}
      focus() { document.activeElement = this; }
      append(...nodes) { for (const n of nodes) { if (typeof n !== "string") { n.parentNode?.removeChild(n); n.parentNode = this; } this.childNodes.push(n); } }
      removeChild(n) { this.childNodes.splice(this.childNodes.indexOf(n), 1); n.parentNode = null; }
      replaceChildren(...nodes) { for (const n of [...this.childNodes]) if (typeof n !== "string") n.parentNode = null; this.childNodes = []; this.append(...nodes); }
      replaceWith(...nodes) {
        const parent = this.parentNode, at = parent.childNodes.indexOf(this);
        for (const n of nodes) n.parentNode?.removeChild(n);
        parent.childNodes.splice(at, 1, ...nodes); for (const n of nodes) n.parentNode = parent; this.parentNode = null;
      }
      contains(node) { for (let n = node; n; n = n.parentNode) if (n === this) return true; return false; }
      has(selector) { return selector.startsWith(".") ? this.className.split(" ").includes(selector.slice(1)) : this.tag === selector; }
      closest(selector) { for (let n = this; n; n = n.parentNode) if (n.has?.(selector)) return n; return null; }
      *all() { for (const n of this.childNodes) if (typeof n !== "string") { yield n; yield* n.all(); } }
      querySelector(selector) { for (const n of this.all()) if (n.has(selector)) return n; return null; }
      querySelectorAll(selector) { return [...this.all()].filter((n) => (selector === "[data-focus]" ? n.attrs["data-focus"] != null : n.has(selector))); }
    }
    const root = new Element("body");
    const document = { activeElement: root };
    const el = (tag, attrs = {}, ...children) => {
      clock += 0.004;
      const node = new Element(tag);
      for (const [key, value] of Object.entries(attrs ?? {})) {
        if (value == null || value === false || key.startsWith("on")) continue;
        if (key === "class") node.className = value;
        else if (key === "style") for (const [prop, v] of Object.entries(value)) node.style.setProperty(prop, v);
        else if (key === "hidden") node.hidden = true;
        else node.setAttribute(key, value);
      }
      node.append(...children.flat(Infinity).filter((c) => c != null && c !== false).map((c) => (typeof c === "object" ? c : String(c))));
      return node;
    };
    const fill = (node, ...children) => node.replaceChildren(...children.flat().filter((c) => c != null && c !== false));
    const keepFocus = (box, render) => {
      const key = box.contains(document.activeElement) ? document.activeElement.dataset.focus : null;
      render();
      if (key) box.querySelectorAll("[data-focus]").find((n) => n.dataset.focus === key)?.focus();
    };
    const t = (key, vars) => (vars ? `${key} ${Object.values(vars).join(" ")}` : key);
    const icon = () => el("span"), formatNumber = String, targetHref = (path) => `#${path}`;
    const editButton = (kind, place, path) => el("button", { "data-focus": `${kind}-${place}-${path}` });
    const nameForm = (kind, place, path) => (state.dist.edit?.kind === kind && state.dist.edit.path === path ? el("form", { class: "m-name-form" }, el("input", { "data-focus": "folder-name" })) : null);
    const dropZone = () => {}, assignTo = () => {}, focusIn = () => {}, scrollToTarget = () => {};
    let filesTexts = 0;
    const filesText = (items) => (filesTexts++, `${items.length} files`);
    const items = [];
    const basket = { list: () => items };
    const keyOf = (item) => item.key, openItems = () => items.filter((item) => !item.target);
    const samePath = (a, b) => a.toLowerCase() === b.toLowerCase();
    const tree = el("ul", { class: "m-tree m-targets" });
    root.append(tree);
    const part = () => ({ textContent: "", setAttribute() {} });
    const shell = { root, dist: { root, tree, here: [], rows: new Map(), thumbs: new Map(), hint: part(), smallPicked: part(), pickAll: {}, pickNone: {}, hereBig: null } };
    const kids = Array.from({ length: COUNT }, (_, i) => ({ name: `Ordner ${i}`, path: `C:\\\\Ziel\\\\Ordner ${i}` }));
    const state = { dist: {
      drives: [{ path: "C:\\\\", label: "" }], drive: "C:\\\\", view: null, edit: null, picked: new Set(), errors: new Map(),
      open: new Set(["C:\\\\", "C:\\\\Ziel"]), children: new Map([["C:\\\\", [{ name: "Ziel", path: "C:\\\\Ziel" }]], ["C:\\\\Ziel", kids]]),
    } };
    const big = () => tree.childNodes[0].childNodes[1].childNodes[0].childNodes[1];  // drive > Ziel > its list
    const isRow = (li) => li.childNodes[0]?.has?.(".m-target-row") || li.childNodes[0]?.has?.(".m-name-form");
    const rows = () => big().childNodes.filter(isRow);
    const names = () => rows().map((li) => li.querySelector(".m-tree-name")?.textContent ?? "form");
    const standIns = () => big().childNodes.filter((li) => !isRow(li));
    const keys = (prefix) => tree.querySelectorAll("[data-focus]").map((n) => n.dataset.focus).filter((k) => k.startsWith(prefix));
    const runAll = () => { const steps = []; while (timers.length) { const before = rows().length, start = clock; timers.shift()(); steps.push([rows().length - before, Math.round(clock - start)]); } return steps; };
""".replace("COUNT", str(COUNT))


def run(body: str):
    return js(f"{DOM}\n{TREE}\n{PICKED}\n{body}")


def test_a_folder_with_28596_subfolders_is_not_built_in_one_go_but_every_row_comes():
    seen = run("""
        renderTargets();
        const first = rows().length;
        const height = standIns().reduce((sum, li) => sum + parseFloat(li.style.height), 0);
        const pending = COUNT - first;
        const steps = runAll();
        const expected = kids.map((k) => k.name);
        done({ first, height, pending, steps: steps.length, most: Math.max(...steps.map(([n]) => n)), least: Math.min(...steps.map(([n]) => n)),
               longest: Math.max(...steps.map(([, ms]) => ms)), all: rows().length, order: JSON.stringify(names()) === JSON.stringify(expected),
               left: standIns().length, look: keys("look-C:\\\\Ziel\\\\").length, open: keys("tgt-C:\\\\Ziel\\\\").length, here: shell.dist.here.length });
    """.replace("COUNT", str(COUNT)))
    assert 0 < seen["first"] <= 1_000, seen  # right away only the beginning ...
    assert seen["height"] == seen["pending"] * 30, seen  # ... the rest keeps its place: no jumping column
    assert seen["steps"] > 10 and seen["least"] > 0 and seen["most"] <= 2_000 and seen["longest"] < 100, seen  # a bit at a time
    assert seen["all"] == COUNT and seen["order"] and seen["left"] == 0, seen  # nothing left out, in the order of the listing
    assert seen["look"] == COUNT and seen["open"] == COUNT and seen["here"] == COUNT + 2, seen  # every row with its buttons


def test_what_has_to_be_there_is_built_at_once_and_the_focus_stays():
    """The opened folder, the one being renamed, the row with the focus and open folders deep in the list."""
    seen = run("""
        const at = (i) => `C:\\\\Ziel\\\\Ordner ${i}`;
        renderTargets();
        runAll();
        document.activeElement = tree.querySelectorAll("[data-focus]").find((n) => n.dataset.focus === `look-${at(15000)}`);
        state.dist.view = at(20000);
        state.dist.edit = { kind: "rename", place: "tree", path: at(25000) };
        state.dist.open.add(at(10000));
        state.dist.children.set(at(10000), [{ name: "Unten", path: `${at(10000)}\\\\Unten` }]);
        renderTargets();
        const now = names();
        const there = [10000, 15000, 20000].map((i) => now.includes(`Ordner ${i}`)).concat(now.includes("form"), keys(`look-${at(10000)}\\\\Unten`).length === 1);
        const inOrder = now.filter((n) => n !== "form").every((n, i, list) => !i || Number(list[i - 1].split(" ")[1]) < Number(n.split(" ")[1]));
        const kept = standIns().reduce((sum, li) => sum + parseFloat(li.style.height), 0) === (COUNT - now.length) * 30;  // drawn again: the column keeps its height
        const focus = document.activeElement.dataset.focus;
        runAll();
        done({ there, inOrder, kept, few: now.length < 2000, focus, all: rows().length, still: document.activeElement.dataset.focus });
    """.replace("COUNT", str(COUNT)))
    assert seen["there"] == [True] * 5 and seen["inOrder"] and seen["few"] and seen["kept"], seen
    assert seen["focus"] == seen["still"] == "look-C:\\Ziel\\Ordner 15000", seen
    assert seen["all"] == COUNT, seen  # the renamed one is a form now, it is counted as a row


def test_a_newer_drawing_stops_the_building_of_the_one_before():
    seen = run("""
        renderTargets();
        timers.shift()?.();
        renderTargets();  // e.g. a file was put into a folder
        runAll();
        done({ all: rows().length, order: JSON.stringify(names()) === JSON.stringify(kids.map((k) => k.name)), here: shell.dist.here.length,
               connected: shell.dist.here.every(({ button }) => button.isConnected) });
    """)
    assert seen == {"all": COUNT, "order": True, "here": COUNT + 2, "connected": True}


def test_rows_built_later_also_offer_the_picked_files_and_they_are_counted_once():
    seen = run("""
        items.push({ key: "k1", name: "a.jpg", size: 5, target: null });
        state.dist.picked.add("k1");
        renderTargets();
        runAll();
        const shown = shell.dist.here.filter(({ button }) => !button.hidden && button.textContent === "mDistHere 1"
          && button.attrs["aria-label"] === `mDistHereLabel 1 files ${button.parentNode.querySelector(".m-tree-name").textContent}`).length;
        done({ shown, all: shell.dist.here.length, counted: filesTexts });
    """)
    assert seen["shown"] == seen["all"] == COUNT + 2, seen
    assert seen["counted"] < 200, seen  # not once per button: that alone took about 400 ms
