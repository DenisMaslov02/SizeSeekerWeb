"""The drives page, the sources to choose from, the tools above the gallery and step 2 without files."""

import re

from sizeseekerweb.app import STATIC_DIR

from .test_layout_ui import js

APP_JS = (STATIC_DIR / "app.js").read_text(encoding="utf-8")


def function(script: str, name: str) -> str:
    """The source of a function of ``script`` that stands on its own."""
    return re.search(rf"^(?:async )?function {name}\(.*?^\}}$", script, re.DOTALL | re.MULTILINE).group(0)


# ---------------------------------------------------------------- drives
def test_the_reserved_partition_comes_last():
    order = js(f"""
        {function(APP_JS, "reservedLast")}
        const order = (...labels) => reservedLast(labels.map((label, i) => ({{ label, i }}))).map((d) => d.i);
        done([order("", "System-reserviert", "Daten", ""), order("System Reserved", "B", "A"), order("SYSTEM-RESERVIERT ", "x"),
          order("Z", "A", null), order("Meine System-reserviert Kopie", "System", "A")]);""")
    assert order == [[0, 2, 3, 1], [1, 2, 0], [1, 0], [0, 1, 2], [0, 1, 2]]
    assert "reservedLast(drives).map((d) => {" in APP_JS  # only where the drives are shown


def test_the_title_of_a_phone_is_built_like_that_of_a_drive():
    """Large letters for what it is, small ones for its name."""
    cards = js(f"""
        const t = (key) => key, driveCard = (...args) => args, driveSpace = (...args) => args;
        {function(APP_JS, "phoneCard")}
        done([phoneCard({{ id: "mtp-1", name: "Pixel", free: 1, total: 4 }}), phoneCard({{ id: "a b", name: "Pixel", free: null, total: 4 }})]);""")
    assert cards == [["#/media/mtp-1", "phone", "mTypePhone", "Pixel", [3, 1, 4]], ["#/media/a%20b", "phone", "mTypePhone", "Pixel", None]]
