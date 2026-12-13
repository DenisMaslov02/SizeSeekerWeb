"""The look of the media area as far as it can be read from the style sheets and scripts."""

import re

import pytest

from sizeseekerweb.app import STATIC_DIR

from .test_ui_texts import MEDIA_JS, texts

STYLE_CSS = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
MEDIA_CSS = (STATIC_DIR / "media.css").read_text(encoding="utf-8")
TRANSFER_JS = (STATIC_DIR / "transfer.js").read_text(encoding="utf-8")

OFF_RULE = '.btn.btn:is(:disabled, [aria-disabled="true"])'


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
