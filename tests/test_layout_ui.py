"""The look of the media area as far as it can be read from the style sheets and scripts."""

import json
import re
import shutil
import subprocess

import pytest

from sizeseekerweb.app import STATIC_DIR

from .test_ui_texts import MEDIA_JS, texts

STYLE_CSS = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
MEDIA_CSS = (STATIC_DIR / "media.css").read_text(encoding="utf-8")
TRANSFER_JS = (STATIC_DIR / "transfer.js").read_text(encoding="utf-8")
UI_JS = (STATIC_DIR / "ui.js").read_text(encoding="utf-8")

NODE = shutil.which("node")

OFF_RULE = '.btn.btn:is(:disabled, [aria-disabled="true"])'


def function(name: str, script: str = MEDIA_JS) -> str:
    """The source of a function of media.js (or of ``script``) that stands on its own."""
    return re.search(rf"^(?:async )?function {name}\(.*?^\}}$", script, re.DOTALL | re.MULTILINE).group(0)


def js(source: str):
    """What ``source`` hands to ``done``, run by node."""
    if NODE is None:
        pytest.skip("node not found")
    source = f"const done = (value) => console.log(JSON.stringify(value));\n{source}"
    run = subprocess.run([NODE, "--input-type=module", "-"], input=source.encode("utf-8"), capture_output=True, timeout=30)
    assert run.returncode == 0, run.stderr.decode("utf-8", "replace")
    return json.loads(run.stdout)


def rules(css: str) -> list[tuple[str, str]]:
    """(selector, declarations) of every rule, also of those inside @media."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    return [(" ".join(selector.split()), body) for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)]


def rule(css: str, selector: str) -> str:
    """The declarations of the one rule with exactly this selector."""
    found = [body for name, body in rules(css) if name == selector]
    assert len(found) == 1, (selector, len(found))
    return found[0]


def colours(css: str, selector: str) -> list[dict[str, str]]:
    return [dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-f]{6})", body)) for name, body in rules(css) if name == selector]


def contrast(one: str, other: str) -> float:
    def light(colour: str) -> float:
        parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (p / 12.92 if p <= 0.04045 else ((p + 0.055) / 1.055) ** 2.4 for p in parts)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    dark, bright = sorted((light(one), light(other)))
    return (bright + 0.05) / (dark + 0.05)


# ---------------------------------------------------------------- buttons that are off
def test_contrast_is_measured_right():
    assert contrast("#ffffff", "#000000") == pytest.approx(21) and contrast("#777777", "#ffffff") == pytest.approx(4.48, abs=0.01)


def test_there_is_one_rule_for_buttons_that_are_off():
    body = rule(STYLE_CSS, OFF_RULE)
    for part in ("background: var(--off-bg)", "border-color: var(--off-border)", "color: var(--off-text)", "filter: none"):
        assert part in body
    others = [name for name, _ in rules(STYLE_CSS) + rules(MEDIA_CSS) if "disabled" in name and name != OFF_RULE]
    assert others == [".m-zoomable:disabled"]  # a picture, not a button with a label
    assert "opacity" not in body


def test_buttons_that_are_off_do_not_react_to_the_mouse():
    # these come after the rule above and are as strong, so they must not mean a button that is off
    for name, body in rules(MEDIA_CSS):
        if ":hover" in name and re.search(r"\.btn\b", name):
            assert ":enabled:hover" in name, name
    assert STYLE_CSS.index(".btn.primary:hover") < STYLE_CSS.index(OFF_RULE)


def test_the_text_of_buttons_that_are_off_can_be_read():
    roots = [r for r in colours(STYLE_CSS, ":root") if "--off-bg" in r]
    assert len(roots) == 2  # light and dark
    for root in roots:
        assert contrast(root["--off-text"], root["--off-bg"]) >= 4.5
        assert root["--off-bg"] != root["--accent"]
    assert all(name in rule(MEDIA_CSS, ".m-lightbox") for name in ("--off-bg", "--off-border", "--off-text"))


def test_the_start_button_says_what_is_missing():
    assert texts("mStartNotReviewed")[0] == "Zum Starten zuerst das Häkchen darüber setzen."
    assert '"aria-describedby": "m-run-blocked m-run-why-off"' in TRANSFER_JS
    assert "why.hidden = !ready;" in TRANSFER_JS  # otherwise the box above says why


# ---------------------------------------------------------------- the basket as a narrow bar
def test_an_empty_basket_folds_and_the_first_file_unfolds_it():
    folded = js(f"""
        const state = {{ basketFolded: false, basketEmpty: null }};
        const basket = {{ count: 0 }};
        {function("noteBasket")}
        const seen = [];
        const now = (count) => {{ basket.count = count; noteBasket(); seen.push(state.basketFolded); }};
        now(0); now(1); now(2); now(0);             // on its own
        state.basketFolded = false; now(0); now(0); // opened by hand while empty
        now(1); state.basketFolded = true; now(2); now(1); // folded by hand while filled
        now(0); now(1);                             // until it is empty or filled again
        done(seen);""")
    assert folded == [True, False, False, True, False, False, False, True, True, True, False]


def test_a_filled_basket_is_open_after_loading_the_page():
    folded = js(f"const state = {{ basketFolded: false, basketEmpty: null }}, basket = {{ count: 3 }};\n{function('noteBasket')}\nnoteBasket(); done(state);")
    assert folded == {"basketFolded": False, "basketEmpty": False}
    assert 'classList.toggle("unknown", state.basketEmpty === null)' in function("syncBasketFold")
    assert rule(MEDIA_CSS, ".m-basket.unknown > *").strip() == "visibility: hidden;"  # its place is kept meanwhile


def test_the_bar_is_a_button_that_says_what_it_does():
    assert '"aria-controls": "m-basket-body", onclick: () => { state.basketFolded = !state.basketFolded; syncBasketFold(); }' in MEDIA_JS
    sync = function("syncBasketFold")
    assert 'setAttribute("aria-expanded", String(!folded))' in sync and "basketFold.title = " in sync and '"aria-label"' in sync
    assert "shell.basketTitle).focus()" not in MEDIA_JS  # not there while it is folded, see basketHome


def test_the_bar_is_for_wide_windows_only():
    wide = MEDIA_CSS[MEDIA_CSS.index("@media not all and (max-width: 1150px) {"):]
    wide = wide[:wide.index("\n}\n")]
    assert MEDIA_CSS.count(".m-basket.folded") == wide.count(".m-basket.folded") > 0
    assert rule(MEDIA_CSS, ".m-basket-count, .m-basket-sum, .m-basket-fold").strip() == "display: none;"  # small ones


# ---------------------------------------------------------------- index and previews above the folder tree
def test_short_lines_keep_the_whole_text_as_tooltip():
    seen = js(f"""
        {function("setLine")}
        {function("setNote")}
        const line = {{ textContent: "", title: "" }};
        setLine(line, "short", "all of it");
        const classes = {{}};
        const note = {{ textContent: "", title: "", hidden: true, classList: {{ toggle: (name, on) => (classes[name] = on) }} }};
        setNote(note, "failed");
        const failed = {{ ...note, ...classes }};
        setNote(note, "", {{ minor: true }});
        done([line, failed, note.hidden]);""")
    assert seen[0] == {"textContent": "short", "title": "all of it"}
    assert (seen[1]["textContent"], seen[1]["title"], seen[1]["hidden"], seen[1]["m-minor"]) == ("failed", "failed", False, False)
    assert seen[2] is True


def test_what_is_left_out_is_in_the_tooltip():
    assert 't("mIndexNone"), indexInfo(source));' in function("updateIndexBox")
    run = function("showRun")
    assert run.count(", all);") == 2 and 'const all = t("mPreviewsRunning", { name: name(run.source), counts: previewCounts(run) });' in run
    assert "setNote(s.prevNote, short ?? note, { full: note, minor });" in run
    assert run.count("minor = ") == 2 and 'minor = key === "mPreviewsDone";' in run  # failed, cancelled, incomplete: the whole text
    for key in ("mIndexShort", "mPreviewsFor", "mPreviewsStopped"):
        german, english = texts(key)
        assert set(re.findall(r"\{\w+\}", german)) == set(re.findall(r"\{\w+\}", english))
    assert texts("mPreviewsOwn") == ["Vorschauen", "Previews"]


def test_the_pause_of_stills_is_told_in_short_and_in_full():
    short, full = (dict(re.findall(r'(\w+): "(\w+)"', re.search(rf"const {name} = \{{(.*?)\}};", MEDIA_JS).group(1)))
                   for name in ("PAUSED_SHORT", "PAUSED_FOR"))
    assert short.keys() == full.keys() == {"transfer", "playing"}
    for reason in short:
        assert all(len(a) < len(b) and len(a) <= 42 for a, b in zip(texts(short[reason]), texts(full[reason])))  # one line
    assert "note(PAUSED_SHORT), { full: note(PAUSED_FOR), minor: true }" in function("showRun")


def test_the_bar_of_the_previews_is_as_high_as_those_of_a_run():
    heights = [re.search(r"height: (\w+);", rule(MEDIA_CSS, name)).group(1) for name in (".m-prev-line .bar", ".m-run-progress .bar")]
    assert heights == ["6px", "6px"]
    assert "el(\"div\", { class: \"m-state\" }, prevSpin, prevText, prevCancel), prevCounts, prevBar.node);" in MEDIA_JS  # a line of its own
    assert "white-space: nowrap" in rule(MEDIA_CSS, ".m-state .index-text, .m-state-more")


# ---------------------------------------------------------------- steps that stay, columns below them
def test_the_steps_stay_below_the_top_bar_and_nothing_shines_through():
    steps, topbar = (next(body for name, body in rules(css) if name == wanted)  # more of both is for small windows
                     for css, wanted in ((MEDIA_CSS, ".m-steps"), (STYLE_CSS, ".topbar")))
    for part in ("position: sticky", "top: calc(var(--topbar-height, 57px) - 4px)", "background: var(--bg)", "height: calc(var(--steps-height) + 4px)"):
        assert part in steps
    assert 0 < int(re.search(r"z-index: (\d+)", steps).group(1)) < int(re.search(r"z-index: (\d+)", topbar).group(1))
    assert "flex-wrap" not in steps  # one line of a known height: the columns begin below it


def test_everything_that_stays_is_below_the_steps():
    stuck = {name: body for name, body in rules(MEDIA_CSS) if "position: sticky" in body or ("position: fixed" in body and "top: var(--" in body)}
    assert {".m-steps", ".m-col", ".m-run-side", ".m-details"} <= stuck.keys()
    assert all(re.search(r"top: (calc\()?var\(--stuck\)", body) for name, body in stuck.items() if name != ".m-steps")
    assert "calc(var(--stuck) + 8px)" in rule(MEDIA_CSS, "html:has(.m-steps)")  # what gets the focus by keyboard
    assert MEDIA_CSS.count("--topbar-height") == 2  # --stuck and the steps themselves


# ---------------------------------------------------------------- the mouse wheel over a column
def test_only_columns_that_scroll_keep_the_mouse_wheel():
    kept = {name: body for name, body in rules(MEDIA_CSS) if "overscroll-behavior" in body}
    assert kept.pop(":is(.m-col, .m-run-side, .m-basket-list).overflows").strip() == "overscroll-behavior-y: contain;"
    assert kept == {".m-col.overflows:not(.m-details)": " overscroll-behavior-y: auto; "}  # small windows


def test_columns_are_watched_for_having_more_than_they_show():
    assert "[sourcesAside, details, basketList].forEach(watchOverflow);" in MEDIA_JS
    assert "[big, small, targets].forEach(watchOverflow);" in MEDIA_JS
    assert "host.watchOverflow(right)" in TRANSFER_JS
    marks = js(f"""
        globalThis.ResizeObserver = class {{ observe() {{}} disconnect() {{}} }};
        globalThis.MutationObserver = ResizeObserver;
        {function("watchOverflow")}
        const marked = (scrollHeight, clientHeight) => {{
          let on = null;
          watchOverflow({{ scrollHeight, clientHeight, children: [], classList: {{ toggle: (name, value) => (on = name === "overflows" && value) }} }});
          return on;
        }};
        done([marked(900, 600), marked(600, 600), marked(601, 600), marked(0, 0)]);""")
    assert marks == [True, False, False, False]  # 1px is rounding


# ---------------------------------------------------------------- the list view
def test_the_list_does_not_widen_the_page():
    # the texts for screen readers in the table (style.css .sr-only) are placed absolutely: without a positioned
    # parent they are not cut off where the table scrolls and push the whole page wider in small windows
    assert "position: absolute" in rule(STYLE_CSS, ".sr-only")
    wrap = rule(MEDIA_CSS, ".m-table-wrap")
    assert "overflow-x: auto" in wrap and "position: relative" in wrap


# ---------------------------------------------------------------- the path in the top bar
CRUMBS = """
    const t = (key, values) => values.path;
    const GAP = 6, ROOM = ROOM_;
    const order = []; // the nodes of the path in the order of the page, side by side
    const rectOf = (n) => {
      let x = 0;
      for (const m of order) {
        if (m.hidden) continue;
        if (m === n) return { left: x, right: x + m.w, width: m.w };
        x += m.w + GAP;
      }
      return { left: 0, right: 0, width: 0 };
    };
    const node = (w) => { const n = { w, hidden: false, setAttribute(key, value) { this[key] = value; }, getBoundingClientRect: () => rectOf(n) }; order.push(n); return n; };
    const content = () => { const shown = order.filter((m) => !m.hidden); return shown.reduce((sum, m) => sum + m.w, 0) + GAP * (shown.length - 1); };
    const crumbs = { classList: { add() {}, remove() {} }, get clientWidth() { return Math.round(ROOM); },
      get scrollWidth() { return Math.max(Math.round(content()), this.clientWidth); }, getBoundingClientRect: () => ({ left: 0, right: ROOM, width: ROOM }) };
    const crumbMore = [node(12), node(8)];
    const widths = WIDTHS_;
    const crumbParts = widths.map(([text, w], i) => [text, "#" + text, i === widths.length - 1 ? [node(w)] : [node(w), node(8)]]);
    FIT_
    fitCrumbs();
    done({ shown: crumbParts.filter(([, , nodes]) => !nodes[0].hidden).map(([text]) => text), more: !crumbMore[0].hidden, left: crumbMore[0]["aria-label"] ?? null });
"""


def crumbs_in(room: float, widths: list) -> dict:
    """What fitCrumbs (ui.js) shows of a path in a bar ``room`` pixels wide; widths as the browser lays them out (1/64 px)."""
    return js(CRUMBS.replace("ROOM_", repr(room)).replace("WIDTHS_", json.dumps(widths)).replace("FIT_", function("fitCrumbs", UI_JS)))


def test_the_current_folder_is_not_cut_off_by_a_part_of_a_pixel():
    path = [["media", 45], ["Kurz", 40], ["Ein_sehr_langer_Ordnername", 810.34375]]
    assert crumbs_in(1200, path) == {"shown": ["media", "Kurz", "Ein_sehr_langer_Ordnername"], "more": False, "left": None}
    # "…", "Kurz" and the current folder: as wide as the bar to the pixel, as measured at 1384 px in German
    assert crumbs_in(902.34375, path) == {"shown": ["Kurz", "Ein_sehr_langer_Ordnername"], "more": True, "left": "media"}
    # a third of a pixel too wide: scrollWidth and clientWidth are rounded and both say 902; the end of the
    # current folder would give way to "…", so "Kurz" goes, too
    assert crumbs_in(902.0, path) == {"shown": ["Ein_sehr_langer_Ordnername"], "more": True, "left": "media › Kurz"}


# ---------------------------------------------------------------- folders
def test_folders_have_a_shape_of_their_own_everywhere():
    assert "content:" in rule(MEDIA_CSS, ".m-tile.m-folder::before, .m-tile.m-folder::after")  # the cards behind
    assert MEDIA_JS.count("folderTile({") == 3 and MEDIA_JS.count('class: "m-tile m-folder"') == 1  # gallery and targets share it
    assert MEDIA_JS.count("tile.setFacts(folderCount(") == 2
    assert 'class: "m-size m-folder-count" }, mediaCount(count))' in function("folderCount")  # the text is the same as before


def test_files_can_still_be_dropped_on_folders():
    assert "dropZone(tile.li, () => folder.path);" in function("targetFolderTile")
    assert "var(--accent)" in rule(MEDIA_CSS, ".m-tile.m-folder.drop") and "outline" in rule(MEDIA_CSS, ".m-folder.drop .m-folder-link")


def test_the_label_of_a_folder_can_be_read():
    def rgb(hue, saturation, light):
        a = saturation * min(light, 1 - light)
        return [light - a * max(-1, min((n + hue / 30) % 12 - 3, 9 - (n + hue / 30) % 12, 1)) for n in (0, 8, 4)]
    styles, words = ([body for name, body in rules(css) if name == ":root" and wanted in body]
                     for css, wanted in ((STYLE_CSS, "--dir"), (MEDIA_CSS, "--folder-text")))
    assert len(styles) == len(words) == 2  # light and dark
    for style, word in zip(styles, words):
        hue, saturation, light = map(int, re.search(r"--dir: (\d+) (\d+)% (\d+)%", style).groups())
        surface = re.search(r"--surface: (#\w{6})", style).group(1)
        mixed = [(part + int(surface[i:i + 2], 16) / 255) / 2 for part, i in zip(rgb(hue, saturation / 100, light / 100), (1, 3, 5))]
        label = "#" + "".join(f"{round(part * 255):02x}" for part in mixed)
        text = re.search(r"--folder-text: (#\w+)", word).group(1).replace("#fff", "#ffffff")
        assert contrast(text, label) >= 4.5
    assert "--folder-label: color-mix(in srgb, var(--folder) 50%, var(--surface))" in rule(MEDIA_CSS, ".m-tile.m-folder")
