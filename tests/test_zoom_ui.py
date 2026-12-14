"""The enlarged view: zooming (rules in zoom_rules.js, run by node), loading the original, and a page that stands still."""

import json
import math
import re
import shutil
import subprocess

import pytest

from sizeseekerweb.app import CSP, STATIC_DIR

from .test_ui_texts import I18N_JS, MEDIA_JS, texts

RULES_JS = (STATIC_DIR / "zoom_rules.js").read_text(encoding="utf-8")
PLAYER_JS = (STATIC_DIR / "player.js").read_text(encoding="utf-8")
STYLE_CSS = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
NODE = shutil.which("node")

FRAME = {"w": 1200, "h": 700}
WIDE = {"w": 1050, "h": 700}  # a fitted 3:2 picture
TALL = {"w": 525, "h": 700}  # a fitted 3:4 picture
FITTED = {"zoom": 1, "x": 0, "y": 0}
MIDDLE = {"x": 0, "y": 0}
PREVIEW = {"w": 1600, "h": 1067}
ORIGINAL = {"w": 6000, "h": 4000}


def js(expression: str, **values):
    """The value of a JavaScript expression that uses zoom_rules.js and ``values``."""
    if NODE is None:
        pytest.skip("node not found")
    given = "".join(f"const {name} = {json.dumps(value)};\n" for name, value in values.items())
    source = f"{RULES_JS}\n{given}console.log(JSON.stringify({expression}));"
    done = subprocess.run([NODE, "--input-type=module", "-"], input=source.encode("utf-8"), capture_output=True, timeout=30)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    return json.loads(done.stdout)


def room(base=WIDE, limit=4, frame=FRAME) -> dict:
    return {"base": base, "frame": frame, "max": limit}


def zoomed(view, zoom, point, room, part=None) -> dict:
    return js("zoomed(view, zoom, point, room, part ?? undefined)", view=view, zoom=zoom, point=point, room=room, part=part)


def on_screen(view, part, base=WIDE) -> tuple:
    """Where a ``part`` of the picture is seen, measured from the middle of the frame."""
    return view["x"] + part["x"] * base["w"] * view["zoom"], view["y"] + part["y"] * base["h"] * view["zoom"]


# ---------------------------------------------------------------- zooming to a point
def test_the_picture_is_fitted_into_the_frame():
    assert js("[fitted(frame, 1.5), fitted(frame, 0.75), fitted(frame, 3)]", frame=FRAME) == [WIDE, TALL, {"w": 1200, "h": 400}]


@pytest.mark.parametrize("point", [{"x": 200, "y": -120}, {"x": -310, "y": 250}, MIDDLE])
def test_what_is_under_the_mouse_stays_there(point):
    view = {"zoom": 1.5, "x": 40, "y": -30}
    part = js("partAt(view, point, base)", view=view, point=point, base=WIDE)
    for zoom in (2, 3.3, 4):
        assert on_screen(zoomed(view, zoom, point, room()), part) == pytest.approx((point["x"], point["y"]))


def test_fitted_is_the_least():
    assert zoomed({"zoom": 1.2, "x": 30, "y": 10}, 0.4, {"x": 300, "y": 200}, room()) == FITTED


def test_a_narrow_picture_gets_back_to_the_mouse_once_it_is_wide_enough():
    point = {"x": 120, "y": 40}
    part = js("partAt(FITTED, point, base)", point=point, base=TALL)
    narrow = zoomed(FITTED, 2, point, room(TALL))
    assert narrow["x"] == 0 and narrow["y"] != 0  # 1050 of 1200 px: in the middle, whatever the mouse points at
    keeps = "keepsAim({ point, part, view }, again ? view : { ...view }, { x: point.x + dx, y: point.y })"
    given = {"point": point, "part": part, "view": narrow}
    assert js(keeps, **given, again=True, dx=4) is True
    assert js(keeps, **given, again=True, dx=5) is False  # the mouse was moved on
    assert js(keeps, **given, again=False, dx=0) is False  # the picture was moved by something else
    assert on_screen(zoomed(narrow, 4, point, room(TALL), part), part, TALL) == pytest.approx((120, 40))


# ---------------------------------------------------------------- how far
def limit(original, dpr=1, base=WIDE) -> float:
    return js("maxZoom(base, original, dpr)", base=base, original=original, dpr=dpr)


def test_limit_before_and_after_the_original_is_there():
    assert limit(None) == limit(None, dpr=2) == 4
    assert limit(ORIGINAL) * WIDE["w"] / ORIGINAL["w"] == pytest.approx(4)  # CSS pixels for a pixel of the original
    assert limit(ORIGINAL, dpr=2) * WIDE["w"] * 2 / ORIGINAL["w"] == pytest.approx(4)  # screen pixels
    assert limit({"w": 600, "h": 400}) == 4  # a small one: not less than before, or the picture would jump
    assert zoomed(FITTED, 50, MIDDLE, room())["zoom"] == 4


def test_the_picture_never_leaves_the_frame():
    far = {"zoom": 2, "x": 5000, "y": -5000}
    assert js("clamped(view, base, frame)", view=far, base=WIDE, frame=FRAME) == {"zoom": 2, "x": 450, "y": -350}  # its edges
    assert js("clamped(view, base, frame)", view=far, base=TALL, frame=FRAME) == {"zoom": 2, "x": 0, "y": -350}  # narrower: middle
    inside = {"zoom": 2, "x": -449, "y": 349}
    assert js("clamped(view, base, frame)", view=inside, base=WIDE, frame=FRAME) == inside


def test_wheel_and_pinch():
    factor = lambda **event: js("wheelFactor(event)", event=event)  # noqa: E731
    notch = factor(deltaY=-100)
    assert 1.2 <= notch <= 1.3
    assert factor(deltaY=100) == pytest.approx(1 / notch) and factor(deltaY=-200) == pytest.approx(notch**2)
    assert factor(deltaY=-3, deltaMode=1) == pytest.approx(notch) == factor(deltaY=-1, deltaMode=2)  # lines, pages
    assert factor(deltaY=-100, ctrlKey=True) == pytest.approx(notch)  # a mouse wheel with Ctrl does not jump
    assert factor(deltaY=-5, ctrlKey=True) == pytest.approx(math.exp(0.05))  # a pinch is followed as it is
    assert 1 < factor(deltaY=-5) < factor(deltaY=-5, ctrlKey=True)


# ---------------------------------------------------------------- the original
def test_the_original_is_loaded_with_the_first_zoom():
    needs = lambda zoom, original: js("needsOriginal({ zoom, x: 0, y: 0 }, original)", zoom=zoom, original=original)  # noqa: E731
    assert needs(1, "idle") is False and needs(1.01, "idle") is True
    assert not any(needs(3, state) for state in ("none", "loading", "shown", "failed"))  # once, and never for stills


@pytest.mark.parametrize("preview, original", [
    (PREVIEW, ORIGINAL),  # 1066.67 was rounded
    ({"w": 1200, "h": 1600}, {"w": 4284, "h": 5712}),
    ({"w": 1600, "h": 137}, {"w": 12011, "h": 1024}),  # a panorama: 0.4 % off
])
def test_the_original_takes_the_place_of_the_preview_without_a_jump(preview, original):
    ratio = js("swappedRatio(preview, original)", preview=preview, original=original)
    assert ratio == preview["w"] / preview["h"]  # so the fitted picture has the same size, and then:
    base = js("fitted(frame, ratio)", frame=FRAME, ratio=ratio)
    view = zoomed(FITTED, 3.7, {"x": 210, "y": -90}, room(base))
    after = js("refitted(view, base, { base, frame, max: maxZoom(base, original, 1) })", view=view, base=base, frame=FRAME, original=original)
    assert after == pytest.approx(view)


def test_a_different_original_keeps_its_own_shape():
    assert js("swappedRatio(preview, original)", preview=PREVIEW, original={"w": 4000, "h": 6000}) == 4000 / 6000


def test_another_window_size_keeps_zoom_and_part():
    view = zoomed(FITTED, 3, {"x": 200, "y": 100}, room())
    small = {"w": 525, "h": 350}
    after = js("refitted(view, before, room)", view=view, before=WIDE, room=room(small, 4, {"w": 600, "h": 350}))
    assert after == pytest.approx({"zoom": 3, "x": view["x"] / 2, "y": view["y"] / 2})
    assert js("refitted(view, before, room)", view=view, before=WIDE, room=room(small, 2))["zoom"] == 2  # the new limit counts
    flat = js("refitted(view, before, room)", view=view, before=WIDE, room=room({"w": 0, "h": 0}, 4, {"w": 600, "h": 0}))
    assert js("refitted(view, before, room)", view=flat, before={"w": 0, "h": 0}, room=room()) == {"zoom": 3, "x": 0, "y": 0}


def test_double_click():
    def target(zoom, original, picture, dpr=1):
        return js("doubleClickZoom({ zoom, x: 0, y: 0 }, original, { base, picture, dpr, max: maxZoom(base, original === 'shown' ? picture : null, dpr) })",
                  zoom=zoom, original=original, picture=picture, dpr=dpr, base=WIDE)
    assert target(1, "shown", ORIGINAL) * WIDE["w"] == pytest.approx(ORIGINAL["w"])  # 100 %
    assert target(1, "shown", ORIGINAL, dpr=2) * WIDE["w"] * 2 == pytest.approx(ORIGINAL["w"])
    assert target(1, "idle", PREVIEW) is None and target(1, "loading", PREVIEW) is None  # the original comes first
    assert target(1, "failed", PREVIEW) * WIDE["w"] == pytest.approx(PREVIEW["w"])
    assert target(1, "shown", {"w": 800, "h": 533}) == 2 == target(1, "none", {"w": 1280, "h": 853})  # small, still
    assert all(target(1.01, state, ORIGINAL) == 1 for state in ("none", "idle", "loading", "shown", "failed"))


# ---------------------------------------------------------------- dragging
def test_a_click_closes_up_to_4_pixels_of_movement():
    assert js("[isDrag(0, 0), isDrag(4, 0), isDrag(0, -4), isDrag(3, 2)]") == [False] * 4
    assert js("[isDrag(5, 0), isDrag(4, 1), isDrag(-3, -3)]") == [True] * 3


# ---------------------------------------------------------------- texts, and what can only be looked at as text
def test_texts_about_the_original():
    block = re.search(r"const ORIGINAL_TEXTS = \{(.*?)\};", MEDIA_JS, re.DOTALL).group(1)
    assert dict(re.findall(r'(\w+): "(\w+)"', block)) == {
        "loading": "mOriginalLoading", "shown": "mOriginalShown", "failed": "mOriginalMissing"}
    assert texts("mOriginalLoading")[0] == "Original wird geladen …"
    assert texts("mOriginalMissing")[0] == "Original nicht verfügbar – Vorschau in 1600 px"
    assert I18N_JS.count('    mOriginalShown: "Original",\n') == 2  # the same word in both languages


def test_the_original_is_no_blob_address():
    assert "img-src 'self' data:;" in CSP and "connect-src 'self';" in CSP  # as before
    assert "createObjectURL" not in MEDIA_JS + RULES_JS


def test_nothing_comes_late():
    load = re.search(r"  async function loadOriginal\(\) \{(.*?)\n  \}\n", MEDIA_JS, re.DOTALL).group(1)
    assert "fetch(url, { signal })" in load
    after = load[load.index("await image.decode();"):]
    assert after.count("if (signal.aborted) return;") == 2  # failed or not, before anything is changed
    assert after.index("if (signal.aborted) return; // another") < after.index("shown = size")
    for name in ("show(item)", "clear()"):
        assert re.search(rf"\n    {re.escape(name)} \{{\n      stop\(\);", MEDIA_JS)


def test_the_browser_does_not_zoom_the_page():
    wheel = re.search(r'dialog\.addEventListener\("wheel", \(event\) => \{\n(.*?)\n  \}, (.*?)\);', MEDIA_JS, re.DOTALL)
    assert wheel.group(1).lstrip().startswith("event.preventDefault();") and wheel.group(2) == "{ passive: false }"


def test_the_room_of_the_scrollbar_is_as_dark_as_the_page_behind_a_dialog():
    css = (STATIC_DIR / "media.css").read_text(encoding="utf-8")
    dims = {
        ".m-confirm": re.search(r"^\.m-confirm::backdrop \{ background: rgb\((.+?) / (\d+)%\); \}$", css, re.MULTILINE),
        ".m-lightbox": re.search(r"^\.m-lightbox \{[^}]*?\n  background: rgb\((.+?) / (\d+)%\);", css, re.MULTILINE),  # the player, too
    }
    for dialog, dim in dims.items():
        colour, share = dim.groups()
        assert f"html.scrolls:has({dialog}:modal) {{ background: color-mix(in srgb, rgb({colour}) {share}%, var(--bg)); }}" in css


def test_the_page_stands_still_behind_every_modal_dialog():
    assert re.search(r"^html:has\(dialog:modal\) \{ overflow: hidden; \}$", STYLE_CSS, re.MULTILINE)
    assert re.search(r"^html\.scrolls:has\(dialog:modal\) \{ scrollbar-gutter: stable; \}$", STYLE_CSS, re.MULTILINE)
    scripts = {path.name: path.read_text(encoding="utf-8") for path in STATIC_DIR.glob("*.js")}
    assert {name: text.count(".showModal()") for name, text in scripts.items() if ".showModal()" in text} == {"media.js": 2, "player.js": 1}
    assert not any("style.overflow" in text for text in scripts.values())  # one solution, in style.css
    # giving the focus back does not scroll the page either
    assert "if (opener?.isConnected) opener.focus({ preventScroll: true });" in MEDIA_JS
    assert "if (lb.opener?.isConnected) lb.opener.focus({ preventScroll: true });" in MEDIA_JS
    assert "if (opener.isConnected && document.activeElement !== opener) opener.focus();" in PLAYER_JS
