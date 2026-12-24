"""The lines of the drives page that tell about scanning all drives, the search index and its duplicates.

They run as they are in app.js, by node, with the real i18n.js, in a small DOM of their own that does with what is
not a node what the browser does: it becomes a text, also null ("null").
"""

import re

from .test_layout_ui import UI_JS, js
from .test_start_ui import APP_JS, function
from .test_ui_texts import I18N_JS

PAGE = f"""
    globalThis.document = {{ documentElement: {{}} }}; // for setLang
    {I18N_JS}
    class Text {{
      constructor(data) {{ this.data = data; this.parentNode = null; }}
      get textContent() {{ return this.data; }}
    }}
    class Element {{
      constructor(tag) {{
        Object.assign(this, {{ tag, className: "", attrs: {{}}, childNodes: [], parentNode: null, hidden: false, disabled: false, value: "", listeners: {{}} }});
      }}
      setAttribute(name, value) {{
        if (name === "hidden" || name === "disabled") this[name] = true;
        else this.attrs[name] = String(value);
      }}
      addEventListener(type, listener) {{ (this.listeners[type] ??= []).push(listener); }}
      get textContent() {{ return this.childNodes.map((node) => node.textContent).join(""); }}
      set textContent(text) {{ this.replaceChildren(...(text == null || text === "" ? [] : [String(text)])); }}
      append(...nodes) {{
        for (let node of nodes) {{
          if (!(node instanceof Element || node instanceof Text)) node = new Text(String(node)); // as the browser does
          if (node.parentNode) node.parentNode.childNodes.splice(node.parentNode.childNodes.indexOf(node), 1);
          node.parentNode = this;
          this.childNodes.push(node);
        }}
      }}
      replaceChildren(...nodes) {{
        for (const node of this.childNodes) node.parentNode = null;
        this.childNodes = [];
        this.append(...nodes);
      }}
      all() {{ return this.childNodes.flatMap((node) => (node instanceof Element ? [node, ...node.all()] : [])); }}
    }}
    const el = (tag, attrs = {{}}, ...children) => {{ // as in ui.js
      const node = new Element(tag);
      for (const [key, value] of Object.entries(attrs)) {{
        if (value == null || value === false) continue;
        if (key === "class") node.className = value;
        else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
        else node.setAttribute(key, value === true ? "" : value);
      }}
      for (const child of children.flat()) if (child != null && child !== false) node.append(child);
      return node;
    }};
    {re.search(r"^export function fill\(.*?^\}$", UI_JS, re.DOTALL | re.MULTILINE).group(0).removeprefix("export ")}
    const icon = () => el("span", {{ class: "icon" }}), showToast = () => {{}};
    /** What can be read of ``node``: nothing of what is hidden. */
    const shown = (node) => (node instanceof Text ? node.data : node.hidden ? "" : node.childNodes.map(shown).join(""));
    const byClass = (root, name) => root.all().filter((node) => node.className.split(" ").includes(name));
    const buttonIn = (root) => root.all().find((node) => node.tag === "button");
    const copy = (value) => JSON.parse(JSON.stringify(value));
    // With ``held`` set to a list, an answer of the server waits there, as it was when asked, until the test lets it go.
    let held = null;
    const answer = async (value) => {{
      const was = copy(value);
      if (held) await new Promise((resolve) => held.push(resolve));
      return was;
    }};
    // Timers run when the test says so.
    const timers = new Map();
    let timerIds = 0, mostTimers = 0;
    const setTimeout = (callback) => (timers.set(++timerIds, callback), (mostTimers = Math.max(mostTimers, timers.size)), timerIds);
    const clearTimeout = (id) => timers.delete(id);
    const settle = () => new Promise((resolve) => setImmediate(resolve));
    const tick = async () => {{
      const due = [...timers.values()];
      timers.clear();
      due.forEach((callback) => callback());
      await settle();
    }};
    const click = async (button) => {{
      button.listeners.click.forEach((listener) => listener());
      await settle();
    }};
    /** The answers that are held, the one asked first first, let go in this order (0 = the first). */
    const letGo = async (...order) => {{
      const waiting = held;
      held = null;
      for (const i of order) {{
        waiting[i]();
        await settle();
      }}
    }};
    let renderToken = 0;
    {function(APP_JS, "rootsText")}
"""

# The search panel with an index of C:, and the server behind it.
SEARCH = f"""{PAGE}
    const ui = {{ query: "", searchKind: "all" }}, SEARCH_LIMIT = 200, resultRow = () => el("li");
    const server = {{ index: {{ entries: 1100, roots: ["C:\\\\"], created_at: 1766500000, errors: 3 }}, build: null, duplicates: {{ state: "none" }} }};
    const api = async (method, url) => {{
      if (method === "POST" && url === "/api/index") {{
        server.build = {{ state: "running", roots: ["C:\\\\"], progress: {{ entries: 10, dirs: 2 }}, started_at: Date.now() / 1000 }};
      }}
      if (method === "DELETE" && url === "/api/index/build") server.build = {{ ...server.build, state: "cancelled" }};
      if (method !== "GET") return {{}};
      if (url === "/api/index") return answer({{ index: server.index, build: server.build, roots: ["C:\\\\"] }});
      if (url.startsWith("/api/duplicates?")) return copy(server.duplicates);
      throw new Error(url);
    }};
    const panel = async () => {{
      renderToken += 1;
      const section = searchPanel(renderToken);
      await settle();
      return section;
    }};
    {function(APP_JS, "searchPanel")}
"""

# The head of the drives page with "Alle scannen", and the server behind it.
DRIVES = f"""{PAGE}
    const server = {{ batch: null }};
    const api = async (method, url) => {{
      if (url === "/api/settings") return {{ scan_on_start: false }};
      if (method === "POST" && url === "/api/scans/all") {{
        server.batch = {{ state: "running", roots: ["C:\\\\", "D:\\\\"], position: 0, failed: [], started_at: Date.now() / 1000, current: {{ progress: {{ dirs: 5, bytes: 10 }} }} }};
      }}
      if (method === "DELETE" && url === "/api/scans/all") server.batch = {{ ...server.batch, state: "cancelled" }};
      if (method !== "GET") return {{}};
      if (url === "/api/scans/all") return answer({{ batch: server.batch, scanned: [], roots: ["C:\\\\", "D:\\\\"] }});
      throw new Error(url);
    }};
    const head = async () => {{
      renderToken += 1;
      const section = drivesHeader(renderToken, () => {{}});
      await settle();
      return section;
    }};
    {function(APP_JS, "drivesHeader")}
"""


def test_the_line_of_duplicates_says_only_what_it_found():
    """Without duplicates only the sentence, not "… gefunden.null"; with them the sentence and the link."""
    said = js(f"""{SEARCH}
        const said = {{}};
        for (const lang of ["de", "en"]) {{
          setLang(lang);
          said[lang] = [];
          for (const groups of [0, 2]) {{
            server.duplicates = {{ state: "ready", total_groups: groups, total_wasted: groups * 3 * 2 ** 20, min_size: 2 ** 20 }};
            const [line] = byClass(await panel(), "dup-line");
            said[lang].push([shown(line), line.childNodes.map((node) => node.tag ?? "text")]);
          }}
        }}
        done(said);""")
    assert said == {
        "de": [["Keine Duplikate ab 1,00 MB gefunden.", ["span"]],
               ["6,00 MB doppelt belegt in 2 Gruppen.Duplikate ansehen", ["span", "a"]]],
        "en": [["No duplicates of 1.00 MB or more found.", ["span"]],
               ["6.00 MB used twice in 2 groups.Show duplicates", ["span", "a"]]],
    }


# ---------------------------------------------------------------- after "Abbrechen"
SCAN_RUNNING = {"de": "Scanne C: (1 von 2) … 5 Ordner, 10 B · 0 sAbbrechen", "en": "Scanning C: (1 of 2) … 5 folders, 10 B · 0 sCancel"}
SCAN_CANCELLED = {"de": "Scan aller Laufwerke abgebrochen.", "en": "Scanning all drives cancelled."}
SCAN_DONE = {"de": "Alle Laufwerke gescannt (C:, D:) – Ordner öffnen sich jetzt sofort.",
             "en": "All drives scanned (C:, D:) – folders now open instantly."}
INDEX_SKIPPED = {"de": "3 Ordner ohne Leserechte wurden übersprungen.", "en": "3 folders without read permission were skipped."}
INDEX_CANCELLED = {"de": "Indexierung abgebrochen. Der bisherige Index bleibt erhalten.", "en": "Indexing cancelled. The previous index is kept."}


def test_the_message_of_a_cancelled_scan_of_all_drives_stays():
    """It stays like the one after the end of a scan. Scanning again afterwards, and the end of that, are as before."""
    said, most = js(f"""{DRIVES}
        const said = {{}};
        for (const lang of ["de", "en"]) {{
          setLang(lang);
          server.batch = null;
          const section = await head(), [line] = byClass(section, "index-line"), [start] = byClass(section, "primary");
          const steps = [shown(line)];
          await click(start);
          steps.push(shown(line));
          await click(buttonIn(line)); // "Abbrechen"
          steps.push(shown(line));
          await tick();
          await tick();
          steps.push(shown(line));
          await click(start); // once more
          steps.push(shown(line));
          server.batch.state = "done";
          await tick();
          steps.push(shown(line));
          await tick();
          steps.push(shown(line));
          said[lang] = steps;
        }}
        done([said, mostTimers]);""")
    assert said == {lang: ["", SCAN_RUNNING[lang], SCAN_CANCELLED[lang], SCAN_CANCELLED[lang], SCAN_RUNNING[lang], SCAN_DONE[lang],
                           SCAN_DONE[lang]] for lang in ("de", "en")}
    assert most == 1  # one look planned at a time


def test_the_message_of_a_cancelled_index_stays():
    """It stays like the one about skipped folders. Indexing again afterwards, and the end of that, are as before."""
    said, most = js(f"""{SEARCH}
        const said = {{}};
        for (const lang of ["de", "en"]) {{
          setLang(lang);
          server.build = null;
          const section = await panel(), [line] = byClass(section, "index-line"), [note] = byClass(section, "index-note");
          const steps = [shown(note)];
          await click(buttonIn(line)); // "Neu indexieren"
          steps.push(shown(note));
          await click(buttonIn(line)); // "Abbrechen"
          steps.push(shown(note));
          await tick();
          await tick();
          steps.push(shown(note));
          await click(buttonIn(line)); // once more
          steps.push(shown(note));
          server.build.state = "done";
          await tick();
          steps.push(shown(note));
          await tick();
          steps.push(shown(note));
          said[lang] = steps;
        }}
        done([said, mostTimers]);""")
    cancelled = {lang: f"{INDEX_CANCELLED[lang]} {INDEX_SKIPPED[lang]}" for lang in ("de", "en")}
    assert said == {lang: [INDEX_SKIPPED[lang], "", cancelled[lang], cancelled[lang], "", INDEX_SKIPPED[lang], INDEX_SKIPPED[lang]]
                    for lang in ("de", "en")}
    assert most == 1


def test_a_look_on_its_way_while_scanning_is_cancelled_leaves_the_message():
    """The look planned before is asking when "Abbrechen" is clicked; its answer comes before or after that of the click."""
    seen = js(f"""{DRIVES}
        setLang("de");
        const seen = [];
        for (const order of [[0, 1], [1, 0]]) {{
          server.batch = null;
          const section = await head(), [line] = byClass(section, "index-line");
          await click(byClass(section, "primary")[0]);
          held = [];
          await tick(); // the next look asks ...
          await click(buttonIn(line)); // ... and "Abbrechen" is clicked before the answer
          await letGo(...order);
          for (let i = 0; i < 3; i += 1) await tick();
          seen.push(shown(line));
        }}
        done(seen);""")
    assert seen == [SCAN_CANCELLED["de"]] * 2


def test_a_look_on_its_way_while_indexing_is_cancelled_leaves_the_message():
    seen = js(f"""{SEARCH}
        setLang("de");
        const seen = [];
        for (const order of [[0, 1], [1, 0]]) {{
          server.build = null;
          const section = await panel(), [line] = byClass(section, "index-line"), [note] = byClass(section, "index-note");
          await click(buttonIn(line));
          held = [];
          await tick();
          await click(buttonIn(line));
          await letGo(...order);
          for (let i = 0; i < 3; i += 1) await tick();
          seen.push(shown(note));
        }}
        done(seen);""")
    assert seen == [f"{INDEX_CANCELLED['de']} {INDEX_SKIPPED['de']}"] * 2
