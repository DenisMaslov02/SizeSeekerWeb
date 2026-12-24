"""Contrast of colours and focus rings, as far as it can be read from the style sheets, light and dark.

WCAG AA: text 4.5:1, what is needed to see a control or the focus 3:1. The colours are taken from the rules themselves,
so that a changed variable is checked wherever it is used here.
"""

import re

import pytest

from .test_layout_ui import MEDIA_CSS, STYLE_CSS, contrast, rule

SHEETS = (STYLE_CSS, MEDIA_CSS)
THEMES = ("light", "dark")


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
