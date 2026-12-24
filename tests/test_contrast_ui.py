"""Contrast of colours and focus rings, as far as it can be read from the style sheets, light and dark.

WCAG AA: text 4.5:1, what is needed to see a control or the focus 3:1. The colours are taken from the rules themselves,
so that a changed variable is checked wherever it is used here.
"""

import re

import pytest

from .test_layout_ui import MEDIA_CSS, STYLE_CSS, contrast, rule
from .test_ui_texts import APP_JS, MEDIA_JS

SHEETS = (STYLE_CSS, MEDIA_CSS)
THEMES = ("light", "dark")
CHROME_PLACEHOLDER = "#757575"  # the grey of placeholders in Chrome, where the app sets none


def blocks(css: str) -> list[tuple[str, dict[str, str], bool]]:
    """(selector, declarations, dark) of every rule; dark: inside @media (prefers-color-scheme: dark)."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    dark = []
    for found in re.finditer(r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{", css):
        depth, i = 1, found.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(css[i], 0)
            i += 1
        dark.append((found.start(), i))
    return [(" ".join(found.group(1).split()), dict(re.findall(r"([\w-]+)\s*:\s*([^;]+?)\s*(?:;|$)", found.group(2))),
             any(start <= found.start() < end for start, end in dark))
            for found in re.finditer(r"([^{}]+)\{([^{}]*)\}", css)]


RULES = [found for css in SHEETS for found in blocks(css)]


def variables(theme: str) -> dict[str, str]:
    light = {k: v for name, body, dark in RULES if name == ":root" and not dark for k, v in body.items()}
    if theme == "light":
        return light
    return light | {k: v for name, body, dark in RULES if name == ":root" and dark for k, v in body.items()}


def declared(selector: str, prop: str, theme: str) -> str | None:
    """The value of ``prop`` in the rules with exactly this selector; in the dark design a rule for it wins."""
    value = None
    for name, body, dark in RULES:
        if name == selector and (theme == "dark" or not dark) and prop in body:
            value = body[prop]
    return value


def split(args: str) -> list[str]:
    """The arguments of a CSS function, split at the commas that are not inside brackets."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(args):
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if ch == "," and depth == 0:
            parts.append(args[start:i].strip())
            start = i + 1
    return parts + [args[start:].strip()]


def colour(expr: str, theme: str, local: dict[str, str] | None = None) -> str:
    """#rrggbb of #hex, hsl(), color-mix(in srgb, ...) and var() in this design (``local``: custom properties of a rule)."""
    names = variables(theme) | (local or {})
    for _ in range(10):
        expr, before = re.sub(r"var\((--[\w-]+)\)", lambda m: names[m.group(1)], expr), expr
        if expr == before:
            break
    return "#" + "".join(f"{round(part):02x}" for part in channels(expr.strip()))


def channels(expr: str) -> list[float]:
    if expr in ("#fff", "white"):
        return [255, 255, 255]
    if found := re.fullmatch(r"#([0-9a-f]{6})", expr):
        return [int(found.group(1)[i:i + 2], 16) for i in (0, 2, 4)]
    if found := re.fullmatch(r"hsl\(([\d.]+) ([\d.]+)% ([\d.]+)%\)", expr):
        hue, saturation, light = float(found.group(1)), float(found.group(2)) / 100, float(found.group(3)) / 100
        a = saturation * min(light, 1 - light)
        return [255 * (light - a * max(-1, min((n + hue / 30) % 12 - 3, 9 - (n + hue / 30) % 12, 1))) for n in (0, 8, 4)]
    if expr.startswith("color-mix(in srgb,"):
        (one, share), (other, _) = (re.fullmatch(r"(.+?)(?: ([\d.]+)%)?", part).groups() for part in split(expr[len("color-mix(in srgb,"):-1]))
        p = float(share) / 100
        return [a * p + b * (1 - p) for a, b in zip(channels(one), channels(other))]
    raise ValueError(f"not a colour this test reads: {expr}")


def colour_of(value: str) -> str:
    """The colour in a shorthand such as ``1px solid var(--border)``."""
    return re.search(r"var\(--[\w-]+\)|#[0-9a-f]{3,6}\b|(?:hsl|color-mix)\(.*\)", value).group(0)


def outline(selectors: list[str], theme: str) -> dict:
    """Width, offset and colour of the ring the last of ``selectors`` gets, the ones before it applying first."""
    ring = {}
    for selector in selectors:
        if value := declared(selector, "outline", theme):
            ring["width"], ring["colour"] = float(re.match(r"([\d.]+)px", value).group(1)), colour_of(value)
        if value := declared(selector, "outline-color", theme):
            ring["colour"] = value
        if value := declared(selector, "outline-offset", theme):
            ring["offset"] = float(value.removesuffix("px"))
    return ring | {"colour": colour(ring["colour"], theme)}


def tile(kind: str, shade: int) -> str:
    """The background of a tile of the treemap (the same in both designs; shade 0 is the lightest)."""
    selector = {"dir": ".tile.kind-dir", "file": ".tile.kind-file, .tile.kind-other, .tile.kind-link", "image": ".tile.kind-image"}[kind]
    hue, saturation, light = re.fullmatch(r"hsl\((\d+) (\d+)% calc\(([\d.]+)% - var\(--l\)\)\)", declared(selector, "background", "light")).groups()
    step = float(re.fullmatch(r"calc\(var\(--shade\) \* ([\d.]+)%\)", declared(".tile", "--l", "light")).group(1))
    return colour(f"hsl({hue} {saturation}% {float(light) - shade * step}%)", "light")


def background(selector: str, theme: str) -> str:
    return colour(declared(selector, "background", theme), theme)


# ---------------------------------------------------------------- focus rings (T6)
def test_the_reading_of_colours_is_right():
    assert colour("hsl(217 62% 50%)", "light") == "#306dcf" and colour("color-mix(in srgb, #ffffff 50%, #000000)", "light") == "#808080"
    assert colour("var(--surface)", "light") == "#ffffff" and colour("var(--surface)", "dark") == "#171e27"
    assert outline([":focus-visible"], "light") == {"width": 3, "colour": "#2563eb", "offset": 2}


@pytest.mark.parametrize("group", [".lang", ".m-seg"])
def test_buttons_in_a_group_that_cuts_off_show_their_focus_inside(group):
    """DE/EN and "Tiles"/"List": the group cuts off what lies outside a button, a pressed button is coloured."""
    assert [body.get("overflow") for name, body, _ in RULES if name == group] == ["hidden"]
    plain, pressed = f"{group} button:focus-visible", f'{group} button[aria-pressed="true"]:focus-visible'
    for theme in THEMES:
        ring = outline([":focus-visible", plain], theme)
        assert ring["offset"] <= -ring["width"], (theme, ring)  # the whole ring inside the button
        assert contrast(ring["colour"], colour("var(--surface)", theme)) >= 3, theme  # the group lies on a surface
        ring = outline([":focus-visible", plain, pressed], theme)
        assert contrast(ring["colour"], background(f'{group} button[aria-pressed="true"]', theme)) >= 3, (theme, ring)


def test_tiles_of_the_treemap_show_their_focus_inside_on_every_shade():
    """The treemap cuts off what lies outside, and the neighbouring tiles cover it. Only folders are links."""
    assert declared(".treemap", "overflow", "light") == "hidden"
    for theme in THEMES:
        ring = outline([":focus-visible", "a.tile:focus-visible"], theme)
        assert ring["offset"] <= -ring["width"], (theme, ring)
        assert min(contrast(ring["colour"], tile("dir", shade)) for shade in range(6)) >= 3, (theme, ring)


def test_the_focus_of_a_picture_is_shown_around_its_tile():
    """On the picture the ring could have its colours; around the picture it would be cut off by the tile."""
    assert declared(".m-tile", "overflow", "light") == "hidden"
    assert declared(".m-tile:has(> .m-thumb:focus-visible)", "outline", "light"), "no ring around the tile"
    for theme in THEMES:
        ring = outline([".m-tile:has(> .m-thumb:focus-visible)"], theme)
        assert ring["offset"] >= 0 and ring["width"] >= 2, (theme, ring)
        for behind in ("var(--bg)", "var(--surface)"):  # the gallery of step 1 lies on the page, the one of step 2 on a panel
            assert contrast(ring["colour"], colour(behind, theme)) >= 3, (theme, behind)
    assert declared(".m-tile > .m-thumb:focus-visible", "outline", "light") == "none"  # not twice


def test_other_focus_rings_stay_as_they_are():
    assert rule(STYLE_CSS, ":focus-visible").strip() == "outline: 3px solid var(--focus); outline-offset: 2px;"
    assert rule(MEDIA_CSS, ".m-folder-link:focus-visible").strip() == "outline-offset: -3px;"
    assert rule(STYLE_CSS, ".crumbs a:focus-visible").strip() == "outline-offset: -3px;"


# ---------------------------------------------------------------- what gets the focus is not hidden (WCAG 2.4.11)
def test_nothing_that_gets_the_focus_hides_below_the_top_bar():
    """The top bar stays at the top of every page. What the browser scrolls into view for the focus (Tab, Shift+Tab)
    begins below it, with room for the ring: on the drives, folders, search and duplicates as on the media page.
    A rule for ``html`` without :has(), which would make every change of a large tree dearer (B6.4)."""
    assert (declared(".topbar", "position", "light"), declared(".topbar", "top", "light")) == ("sticky", "0")
    padding = re.fullmatch(r"calc\(var\(--topbar-height, 57px\) \+ (\d+)px\)", declared("html", "scroll-padding-top", "light") or "")
    assert padding, declared("html", "scroll-padding-top", "light")
    ring = outline([":focus-visible"], "light")
    assert int(padding.group(1)) >= ring["width"] + ring["offset"], (padding.group(0), ring)
    # the height of the top bar on every page: media.js, which app.js imports, watches it from the start
    assert 'import { renderMedia } from "./media.js";' in APP_JS
    assert re.search(r'^const topbar = document\.querySelector\("\.topbar"\);$', MEDIA_JS, re.MULTILINE)
    assert re.search(r'^new ResizeObserver\(\(\) => document\.documentElement\.style\.setProperty\("--topbar-height", '
                     r'`\$\{topbar\.offsetHeight\}px`\)\)\.observe\(topbar\);$', MEDIA_JS, re.MULTILINE)
    # the media page keeps its own: below the top bar and the steps (the more specific rule wins)
    assert declared("html:has(.m-steps)", "scroll-padding-top", "light") == "calc(var(--stuck) + 8px)"
    assert [name for name, body, _ in RULES if "scroll-padding-top" in body] == ["html", "html:has(.m-steps)"]


# ---------------------------------------------------------------- text (T7)
# (text, its rule, the rule of what lies behind it)
TEXTS = [
    ("mark of a checked file that is the same", ".mark.good", ".mark"),
    ("mark of a checked file that differs", ".mark.bad", ".mark"),
    ("drive that was scanned", ".scanned-badge", ".drive"),
    ("verdict: identical", ".verdict.identical", ".dup-group"),
    ("verdict: different", ".verdict.different", ".dup-group"),
    ("space that duplicates take", ".dup-wasted", ".dup-group"),
    ("message", ".toast", ".toast"),
    ("error message", ".toast.error", ".toast.error"),
]


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("what, text, behind", TEXTS, ids=[t[0] for t in TEXTS])
def test_coloured_text_can_be_read(what, text, behind, theme):
    fg, bg = colour(declared(text, "color", theme), theme), background(behind, theme)
    assert contrast(fg, bg) >= 4.5, (fg, bg, round(contrast(fg, bg), 2))


@pytest.mark.parametrize("theme", THEMES)
def test_placeholders_can_be_read(theme):
    fg = declared("::placeholder", "color", theme) or CHROME_PLACEHOLDER
    assert contrast(colour(fg, theme), background(".input", theme)) >= 4.5, (theme, fg)


@pytest.mark.parametrize("theme", THEMES)
def test_text_on_the_tiles_of_the_treemap_can_be_read(theme):
    assert declared(".tile-size", "opacity", theme) in (None, "1")  # the size is as white as the name
    white = colour(declared(".tile", "color", theme), theme)
    for kind in ("dir", "file", "image"):
        assert contrast(white, tile(kind, 0)) >= 4.5, (kind, tile(kind, 0))  # the lightest shade
    assert contrast(colour(declared(".tile.kind-rest", "color", theme), theme), colour("hsl(var(--rest))", theme)) >= 4.5


@pytest.mark.parametrize("theme", THEMES)
def test_text_on_a_folder_tile_under_the_mouse_can_be_read(theme):
    """Under the mouse a folder tile gets lighter (filter: brightness(), every channel times the factor); its white text
    keeps 4.5:1 on every shade. Only folders are links; the other tiles stay as they are under the mouse."""
    assert [name for name, _, _ in RULES if re.search(r"\.(tile|treemap)(?![\w-])", name) and ":hover" in name] == ["a.tile:hover"]
    factor = float(re.fullmatch(r"brightness\(([\d.]+)\)", declared("a.tile:hover", "filter", theme)).group(1))
    white = colour(declared(".tile", "color", theme), theme)
    for shade in range(6):
        lit = "#" + "".join(f"{min(255, round(int(tile('dir', shade)[i:i + 2], 16) * factor)):02x}" for i in (1, 3, 5))
        assert contrast(white, lit) >= 4.5, (shade, lit, round(contrast(white, lit), 2))


@pytest.mark.parametrize("theme", THEMES)
def test_the_name_of_a_folder_under_the_mouse_can_be_read(theme):
    card = dict(next(body for name, body, _ in RULES if name == ".m-tile.m-folder"))
    paper = colour("var(--folder-paper)", theme, {k: v for k, v in card.items() if k.startswith("--")})
    name = colour(declared(".m-folder-link:hover .m-name", "color", theme), theme)
    assert contrast(name, paper) >= 4.5, (name, paper)


# ---------------------------------------------------------------- what shows a control (T7, WCAG 1.4.11)
@pytest.mark.parametrize("theme", THEMES)
def test_input_fields_and_lists_have_a_border_that_can_be_seen(theme):
    """A field is as light as the surface it lies on; only its border shows where it is."""
    border = colour(colour_of(declared(".input", "border", theme)), theme)
    for behind in ("var(--surface)", "var(--bg)"):  # in panels and columns, and on the page (toolbars)
        assert contrast(border, colour(behind, theme)) >= 3, (border, behind)


@pytest.mark.parametrize("theme", THEMES)
def test_the_card_of_a_dangerous_run_has_a_border_that_can_be_seen(theme):
    border = colour(colour_of(declared(".m-card.danger", "border", theme)), theme)
    for behind in ("var(--surface)", "var(--bg)"):
        assert contrast(border, colour(behind, theme)) >= 3, (border, behind)
    assert contrast(colour(declared(".btn.danger", "color", theme), theme), background(".btn.danger", theme)) >= 4.5


@pytest.mark.parametrize("theme", THEMES)
def test_red_bars_can_be_seen_on_their_track(theme):
    assert contrast(background(".level-high .bar-fill", theme), background(".bar", theme)) >= 3
