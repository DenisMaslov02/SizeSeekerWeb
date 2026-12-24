"""The lines of the drives page that tell about the search index and its duplicates.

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
    const copy = (value) => JSON.parse(JSON.stringify(value));
    // Timers run when the test says so.
    const timers = new Map();
    let timerIds = 0;
    const setTimeout = (callback) => (timers.set(++timerIds, callback), timerIds);
    const clearTimeout = (id) => timers.delete(id);
    const settle = () => new Promise((resolve) => setImmediate(resolve));
    const tick = async () => {{
      const due = [...timers.values()];
      timers.clear();
      due.forEach((callback) => callback());
      await settle();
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
      if (url === "/api/index") return copy({{ index: server.index, build: server.build, roots: ["C:\\\\"] }});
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
