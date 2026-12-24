"""Step 3 of the media area: every code of the server has a text, and the rules in transfer_rules.js.

The codes are collected from the Python code, so that a new one without a text fails here. The rules are run
by node where there is one, the rest can only be looked at as text.
"""

import ast
import inspect
import json
import re
import shutil
import subprocess
import textwrap

import pytest

from sizeseekerweb import media_plan, media_sources, media_transfer, wpd
from sizeseekerweb.app import STATIC_DIR
from sizeseekerweb.media_transfer import CONFIRMATION, ORIGINALS, STATUSES, TransferManager, TransferRun

from .test_layout_ui import function as js_function
from .test_layout_ui import js as page_js

TRANSFER_JS = (STATIC_DIR / "transfer.js").read_text(encoding="utf-8")
RULES_JS = (STATIC_DIR / "transfer_rules.js").read_text(encoding="utf-8")
MEDIA_JS = (STATIC_DIR / "media.js").read_text(encoding="utf-8")
BASKET_JS = (STATIC_DIR / "basket.js").read_text(encoding="utf-8")
I18N_JS = (STATIC_DIR / "i18n.js").read_text(encoding="utf-8")


def texts(key: str) -> list[str]:
    found = re.findall(rf'^    {key}: "(.+)",$', I18N_JS, re.MULTILINE)
    assert len(found) == 2 and found[0] != found[1], key  # German and English
    return found


def table(name: str) -> dict[str, str]:
    """Code -> key of its text."""
    block = re.search(rf"export const {name} = \{{(.*?)\}};", RULES_JS, re.DOTALL).group(1)
    return dict(re.findall(r'(\w+): "(\w+)"', block))


TABLES = {name: table(name) for name in re.findall(r"export const (\w+) = \{", RULES_JS)}


# ---------------------------------------------------------------- codes of the server
# Words in the Python code that look like codes, but never reach the page as one it has to explain.
NOT_CODES = {
    "copy", "move", "local", "mtp", "pending", "done", "error", "after_file", "now", "permanent", "recycle_bin",  # facts, used as such
    "run", "file", "part", "end", "delete", "delete_start", "delete_begin", "delete_checked", "delete_end", "part_removed", "closed",  # lines of the log
    "event", "nr", "parts_left", "volume", "leftover", "confirm", "files", "free",  # names of fields
    "gone", "there", "changed", "later", "refused", "removed", "not_recycled", "wrong_file",  # only used inside
    "rb", "xb", "surrogatepass", "backslashreplace", "milliseconds", "winerror", "in", "runs", "code", "app_folder",
}
FOLDERS = ("check_folder_name", "_check_folder", "_child", "_folder_error", "_rename_folder", "create_folder", "rename_folder")  # test_ui_texts.py


def words(*parts) -> set[str]:
    """Everything in the source of these functions and classes that looks like a code."""
    found = set()

    def visit(node):
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in FOLDERS:
            return
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.fullmatch(r"[a-z]+(_[a-z]+)*", node.value):
            found.add(node.value)
        skipped = node.keys if isinstance(node, ast.Dict) else [node.slice] if isinstance(node, ast.Subscript) else []
        for child in ast.iter_child_nodes(node):
            if child not in skipped:
                visit(child)

    for part in parts:
        visit(ast.parse(textwrap.dedent(inspect.getsource(part))))
    return found


def raised(error: str, *parts) -> set[str]:
    """The codes with which these functions and classes raise (or make) this error."""
    return set(re.findall(rf'{error}\(\s*"(\w+)"', "".join(inspect.getsource(part) for part in parts)))


def doubts() -> set[str]:
    return (set(re.findall(r'\bdoubt(?:, f\.detail)? = (?:f\.doubt or )?"(\w+)"', inspect.getsource(media_transfer)))
            | {"not_proven"})


def test_there_is_no_code_without_a_text():
    known = {code for codes in TABLES.values() for code in codes}
    found = words(media_transfer) - NOT_CODES
    assert len(found) > 70 and {"mismatch", "copy_lost", "insufficient_space", "unknown_run", "second_read"} <= found
    assert found - known == set(), "a new code? it needs a text in transfer_rules.js and i18n.js"
    assert not NOT_CODES & known


def test_every_text_is_there_in_both_languages():
    keys = set(re.findall(r'"(m[A-Z]\w+)"', TRANSFER_JS + RULES_JS))
    assert len(keys) > 200
    for key in keys:
        german, english = texts(key)
        assert set(re.findall(r"\{\w+\}", german)) == set(re.findall(r"\{\w+\}", english)), key
    for name in ("COPY_REASONS", "ORIGINAL_REASONS", "START_ERRORS"):
        assert len(set(TABLES[name].values())) == len(TABLES[name])
        assert all(text[-1] in ".?…}" or text.endswith("{target}") for key in TABLES[name].values() for text in texts(key))


def test_statuses_and_phases():
    assert TABLES["STATUSES"].keys() == set(STATUSES)
    assert TABLES["ORIGINALS"].keys() == set(ORIGINALS)
    assert TABLES["PHASES"].keys() == set(re.findall(r'_begin\("(\w+)"\)', inspect.getsource(TransferRun)))


def test_reasons_for_files_that_were_not_copied():
    codes = raised("Problem", media_transfer._refused, media_transfer._Drive, media_transfer._Phone, TransferRun)
    codes |= raised("NotOnPhoneError", media_sources.PhoneFiles.find)
    codes |= (words(media_transfer._target_problem, TransferRun._verify) - {"winerror", "verifying"})
    codes |= set(re.findall(r'f\.reason = "(\w+)"', inspect.getsource(TransferManager._file)))
    codes |= words(TransferRun._process, TransferRun.run, TransferRun._conclude) - NOT_CODES - set(STATUSES) - {"done", "error", "reason", "status"}
    codes |= {"on_phone", "not_local"}  # _refused
    assert {"not_indexed", "invalid_name", "incomplete_read", "file_too_large", "same_file", "log_not_writable"} <= codes
    assert codes == TABLES["COPY_REASONS"].keys()


def test_reasons_for_originals_that_stay_or_are_unclear():
    parts = media_transfer._check_copy, media_transfer._copy_held, media_transfer._ToBin, media_transfer._OnPhone, media_transfer.Deletion
    inside = {"deleting", "checking", "waiting", "running", "done", "cancelled", "error", "log_not_writable", *ORIGINALS}
    codes = words(*parts) - NOT_CODES - inside | {"cancelled"}
    codes |= raised("Problem", media_transfer.BinState, media_transfer._Drive._lstat) | doubts()
    codes |= raised("NotDeletedError", wpd.DeletingDevice) | raised("NotOnPhoneError", media_sources.PhoneFiles)
    codes |= set(re.findall(r'refuse\(f, "(\w+)"', inspect.getsource(TransferManager.delete_preview)))
    codes |= {"on_phone", "not_local"}  # _refused
    assert {"second_read_differs", "no_recycle_bin", "last_copy", "phone_refuses", "unknown_type", "stopped", "copy_lost"} <= codes
    assert codes == TABLES["ORIGINAL_REASONS"].keys()


def test_reasons_why_nothing_starts():
    start = raised("TransferError", TransferManager.prepare, TransferManager._check_targets, TransferManager.start)
    start |= raised("PlanError", media_plan.check_target_format, media_plan.check_local_drive, media_plan.check_pc_folder)
    assert TABLES["START_ERRORS"].keys() == start | {"basket_not_saved", "offline"}
    delete = raised("TransferError", TransferManager._moved, TransferManager.delete, media_transfer.parse_confirmation)
    assert TABLES["DELETE_ERRORS"].keys() == delete | {"offline"}
    assert TABLES["RUN_ERRORS"].keys() == set(re.findall(r'state, error = "error", (?:error or )?"(\w+)"', inspect.getsource(TransferRun.run)))
    assert TABLES["DELETION_ERRORS"].keys() == set(re.findall(r'self\.error = (?:self\.error or )?"(\w+)"', inspect.getsource(media_transfer.Deletion)))


def test_unknown_codes_say_something():
    assert all("{code}" in text for text in texts("mWhyUnknown"))
    assert 'return t("mWhyUnknown", { code: ' in TRANSFER_JS


# ---------------------------------------------------------------- texts as they were ordered
def test_words_of_the_order():
    wanted = {
        "mStepOverview": "Übersicht & Ausführen",
        "mModeTitle": "Was passiert mit den Originalen?",
        "mModeCopyText": "Originale bleiben, wo sie sind",
        "mModeMoveText": "Originale werden erst gelöscht, wenn jede Kopie geprüft ist, und nur nach einer zweiten Bestätigung",
        "mReviewed": "Ich habe die Übersicht geprüft",
        "mStartMove": "Kopieren und prüfen (noch nichts löschen)",
        "mStep2": "Schritt 2: Originale löschen?",
        "mDelPermanent": "Handy: endgültig",
        "mDelRecycle": "{drive}: in den Papierkorb",
        "mDelWarning": "Auf dem Handy gibt es keinen Papierkorb. Gelöschte Originale sind endgültig weg. "
                       "Die geprüften Kopien liegen in den Zielordnern.",
        "mDelWord": "Zum Bestätigen LÖSCHEN eintippen",
        "mDelButton": "{count} Originale löschen",
        "mKeepOriginals": "Nicht löschen, Originale behalten",
        "mRemoveFinished": "Erledigte aus dem Korb entfernen",
        "mOpenLog": "Protokoll öffnen",
    }
    assert {key: texts(key)[0] for key in wanted} == wanted
    assert texts("mStepOverview")[1] == "Review & run"
    assert all(CONFIRMATION in text for text in texts("mDelWord"))
    assert "mOverLater" not in I18N_JS


def test_the_drive_of_originals_on_the_pc_has_one_colon():
    """The finished text, in German and English: "C: in den Papierkorb", not "C:: in den Papierkorb"."""
    sources = {"dir-1": {"path": "C:\\Bilder\\2024"}, "dir-2": {"path": "j:\\Fotos"}}
    said = page_js(f"""
        globalThis.document = {{ documentElement: {{}} }}; // for setLang
        {I18N_JS}
        const sources = {json.dumps(sources)};
        const host = {{ source: (id) => sources[id] }};
        {js_function("placeName", TRANSFER_JS)}
        const said = {{}};
        for (const lang of ["de", "en"]) {{
          setLang(lang);
          said[lang] = [
            placeName({{ source: "dir-1", name: "Bilder", how: "recycle_bin" }}),
            placeName({{ source: "dir-2", name: "Fotos", how: "recycle_bin" }}),
            placeName({{ source: "dir-gone", name: "Alt", how: "recycle_bin" }}), // a source the page no longer knows
            placeName({{ source: "mtp-1", name: "Pixel", how: "permanent" }}),
          ];
        }}
        done(said);""")
    assert said == {
        "de": ["C: in den Papierkorb", "J: in den Papierkorb", "Alt: in den Papierkorb", "Handy: endgültig"],
        "en": ["C: to the recycle bin", "J: to the recycle bin", "Alt: to the recycle bin", "Phone: for good"],
    }


# ---------------------------------------------------------------- what can only be read
def body_of(function: str) -> str:
    start = TRANSFER_JS.index(f"function {function}(")
    return TRANSFER_JS[start:TRANSFER_JS.index("\n}\n", start)]


def test_the_word_typed_by_the_user_is_what_is_sent():
    assert "CONFIRMATION" not in TRANSFER_JS and CONFIRMATION not in TRANSFER_JS and "\\u00d6" not in TRANSFER_JS
    assert TRANSFER_JS.count("confirm:") == 1 and "{ confirm: input.value, files: " in body_of("deleteOriginals")
    assert set(re.findall(r"input\.value = (.*?);", TRANSFER_JS)) == {'""'}  # the page only ever empties the field
    assert not re.search(r'"input", \{[^}]*\b(value|placeholder|name|form):[^}]*"m-del-word"', TRANSFER_JS)


def test_only_the_button_deletes():
    assert TRANSFER_JS.count("deleteOriginals(") == 2  # the function and the click on the button
    assert 'class: "btn danger", type: "button", onclick: () => deleteOriginals(' in body_of("questionCard")
    assert "button.disabled = !isConfirmed(input.value);" in body_of("questionCard")
    assert '"form"' not in TRANSFER_JS and "keydown" not in TRANSFER_JS  # so Enter in the field does nothing
    deleting = body_of("deleteOriginals")
    assert deleting.index("if (s.deleting") < deleting.index("s.deleting = true") < deleting.index("await")


def test_a_run_starts_with_what_is_stored_and_was_looked_at():
    start = body_of("startRun")
    steps = ["if (s.starting || !s.reviewed) return", "s.starting = true", "if (!(await basket.save())) throw", "await basket.load()",
             "if (!unchanged()) throw", 'api("POST", RUNS, { mode })', "forgetChoices()"]
    assert [start.index(step) for step in steps] == sorted(start.index(step) for step in steps)
    assert 's.mode = "copy";\n  s.reviewed = false;' in body_of("forgetChoices") and '  mode: "copy",\n  reviewed: false,' in TRANSFER_JS
    assert "s.reviewed = false;" in body_of("planChanged") and "planChanged();" in MEDIA_JS
    assert "return this.#loaded && !this.#dirty && this.#refused === before;" in BASKET_JS


def test_names_are_never_taken_for_html():
    assert "innerHTML" not in TRANSFER_JS + RULES_JS and "insertAdjacentHTML" not in TRANSFER_JS
    assert re.search(r'/log`, target: "_blank", rel: "noopener"', TRANSFER_JS)


# ---------------------------------------------------------------- the rules, run by node
NODE = shutil.which("node")


def js(expression: str):
    """The value of a JavaScript expression that uses transfer_rules.js."""
    if NODE is None:
        pytest.skip("node not found")
    source = f"{RULES_JS}\nconsole.log(JSON.stringify({expression}));"
    done = subprocess.run([NODE, "--input-type=module", "-"], input=source.encode("utf-8"), capture_output=True, timeout=30)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    return json.loads(done.stdout)


def file(nr, status="copied", reason=None, original=None, original_reason=None, **more) -> dict:
    return {"nr": nr, "status": status, "reason": reason, "original": original, "original_reason": original_reason,
            "source_type": "mtp", "size": 10, **more}


def groups(mode, files, options="{}", state="done") -> dict[str, list]:
    run = json.dumps({"mode": mode, "state": state})
    found = js(f"resultGroups({run}, {json.dumps(files)}, {options}).map((g) => [g.key, g.problem, g.files.map((f) => [f.file.nr, f.reason])])")
    problems = [problem for _, problem, _ in found]
    assert problems == sorted(problems, reverse=True)  # these come first
    return {key: entries for key, _, entries in found}


def finished(mode, files, kept=False, state="done") -> list[int]:
    run = json.dumps({"mode": mode, "state": state})
    return js(f"finishedFiles({run}, {json.dumps(files)}, {json.dumps(kept)}).map((f) => f.nr)")


def test_the_word_is_compared_character_by_character():
    words = [CONFIRMATION, "löschen", "Löschen", CONFIRMATION + " ", " " + CONFIRMATION, "LÖSCHEN", "LOESCHEN", "DELETE", ""]
    assert js(f"{json.dumps(words)}.map(isConfirmed)") == [True] + [False] * 8


def test_results_of_copying():
    files = [file(1), file(2, "already_saved"), file(3, "failed", "mismatch"), file(4, "skipped", "not_indexed"), file(5, "not_processed", "cancelled")]
    assert groups("copy", files, state="cancelled") == {
        "failed": [[3, "mismatch"]], "skipped": [[4, "not_indexed"]], "not_processed": [[5, "cancelled"]], "copied": [[1, None]],
        "already_saved": [[2, None]]}
    assert finished("copy", files, state="cancelled") == finished("copy", files) == [1, 2]
    assert finished("move", files, kept=True, state="cancelled") == []


MOVED = [
    file(1, original="deleted"), file(2, original="recycled"), file(3, original="unconfirmed", original_reason="gone_after_error"),
    file(4, original="still_there"), file(5, original="kept", original_reason="file_changed"), file(6, reason="second_read_differs"),
    file(7, original="deleted", original_reason="copy_lost"), file(8, original="deleted_permanently", original_reason="not_in_recycle_bin"),
    file(9, "failed", "read_error"), file(10, original="kept", original_reason="cancelled"), file(11), file(12, "already_saved"),
    file(13, original="kept", original_reason="copy_missing"), file(14, original="kept", original_reason="phone_refuses"),
]


def test_unclear_originals_never_count_as_deleted():
    found = groups("move", MOVED, "{ kept: true, refused: new Map([[12, 'no_recycle_bin']]) }")
    assert (found["deleted"], found["recycled"]) == ([[1, None]], [[2, None]])
    assert found["unconfirmed"] == [[3, "gone_after_error"]] and found["still_there"] == [[4, None]]
    assert found["copy_lost"] == [[7, "copy_lost"]] and found["deleted_permanently"] == [[8, "not_in_recycle_bin"]]
    assert found["stays"] == [[5, "file_changed"], [6, "second_read_differs"], [12, "no_recycle_bin"], [13, "copy_missing"], [14, "phone_refuses"]]
    assert found["kept"] == [[10, None], [11, None]]


def test_nothing_is_said_about_originals_before_the_decision():
    assert groups("move", [file(1), file(2, original="deleted")], "{ asking: true }") == {"deleted": [[2, None]], "copied": [[1, None], [2, None]]}
    assert "kept" not in groups("move", [file(1)])  # nobody said so


def test_only_finished_files_leave_the_basket():
    assert finished("move", MOVED) == [1, 2]
    assert finished("move", MOVED, kept=True) == [1, 2, 10, 11, 12, 14]


def test_progress():
    current = {"nr": 1, "size": 200, "bytes": 100}
    percent = [js(f"filePercent({json.dumps({**current, 'phase': phase})}, {json.dumps(file(1))}, 'move')")
               for phase in ("copying", "verifying", "second_read")]
    assert [round(p) for p in percent] == [17, 50, 83]
    assert js(f"filePercent({json.dumps({**current, 'phase': 'verifying'})}, {json.dumps(file(1))}, 'copy')") == 75
    run = {"state": "running", "bytes": 100, "bytes_done": 100, "files": 1, "files_done": 0}
    assert js(f"[runPercent({json.dumps(run)}), runPercent({json.dumps({**run, 'state': 'done'})})]") == [99, 100]


def remaining(samples, left=(1000, 0)) -> float | None:
    """``samples``: (second, bytes done, files that failed[, files done]); ``left``: bytes and files"""
    return js(f"""(() => {{
        const time = new RemainingTime();
        for (const [now, bytes, failed, files = 0] of {json.dumps(samples)}) {{
            time.add(now, {{ bytes_done: bytes, files_done: files, counts: {{ skipped: 0, failed }} }});
        }}
        return time.seconds({{ bytes: {left[0]}, bytes_done: 0, files: {left[1]}, files_done: 0 }});
    }})()""")


def test_remaining_time_is_only_told_when_the_speed_is_known():
    steady = [(i, 100 * i, 0) for i in range(21)]
    assert remaining(steady) == 10
    assert remaining(steady[:8]) is None  # too early
    assert remaining([(i, 100 * i if i < 10 else 1000 + 5 * i, 0) for i in range(21)]) is None  # changes too much
    assert remaining([(i, 500, 0) for i in range(21)]) is None  # stands still
    assert remaining([(i, 100 * i + (50_000 if i > 15 else 0), int(i > 15)) for i in range(21)]) is None  # skipped, not read
    assert remaining([*steady, (500, 2100, 0)]) is None  # the PC slept


def test_many_small_files_take_their_time():
    small = [(i, 3000 * 50 * i, 0, 50 * i) for i in range(21)]  # 50 files of 3000 bytes in a second
    assert 190 < remaining(small, (3000 * 10_000, 10_000)) < 210


def test_another_list_is_noticed():
    preview = {"run": "a", "sources": [{"source": "s", "how": "permanent", "bytes": 1, "numbers": [1, 2]}], "refused": [{"nr": 3, "reason": "x", "detail": "1"}]}

    def key(**changes):
        return js(f"previewKey({json.dumps({**preview, **changes})})")

    assert key() == key(refused=[{"nr": 3, "reason": "x", "detail": "2"}])
    assert key() != key(refused=[]) and key() != key(run="b")
    assert key() != key(sources=[{**preview["sources"][0], "numbers": [1]}]) != key(sources=[{**preview["sources"][0], "how": "recycle_bin"}])
