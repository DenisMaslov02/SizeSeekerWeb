"""Error codes the UI shows must have a text in both languages (there is no JavaScript runner here)."""

import re

import pytest

from sizeseekerweb.app import STATIC_DIR
from sizeseekerweb.media_preview import DEVICE_FAILED, INDEX_OUTDATED, SOURCE_GONE

MEDIA_JS = (STATIC_DIR / "media.js").read_text(encoding="utf-8")
APP_JS = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
I18N_JS = (STATIC_DIR / "i18n.js").read_text(encoding="utf-8")


def error_texts() -> dict[str, str]:
    block = re.search(r"const ERROR_TEXTS = \{(.*?)\};", MEDIA_JS, re.DOTALL).group(1)
    return dict(re.findall(r'(\w+): "(\w+)"', block))


def texts(key: str) -> list[str]:
    found = re.findall(rf'^    {key}: "(.+)",$', I18N_JS, re.MULTILINE)
    assert len(found) == 2 and found[0] != found[1]  # German and English
    return found


@pytest.mark.parametrize("code", [SOURCE_GONE, DEVICE_FAILED, INDEX_OUTDATED, "device_busy", "cache_locked",
                                  "ffmpeg_missing", "insufficient_space"])
def test_codes_of_runs_and_jobs_are_translated(code):
    assert texts(error_texts()[code])


def test_sentence_about_a_failed_run():
    for text in texts("mPreviewsFailed"):
        assert re.search(r"\): \{message\} [A-Z]", text)  # the message brings its own full stop or question mark
    for code in (SOURCE_GONE, DEVICE_FAILED):
        assert all(text[-1] in ".?" for text in texts(error_texts()[code]))


def test_files_without_a_possible_preview_are_shown_if_there_are_any():
    assert all("{count}" in text for text in texts("mPreviewsNone"))
    assert re.search(r'if \(run\.no_preview > 0\) note \+= .*"mPreviewsNone"', MEDIA_JS)


def test_errors_of_runs_and_jobs_are_never_shown_raw():
    assert "runError(run.error)" in MEDIA_JS and "runError(job.error)" in MEDIA_JS
    assert not re.search(r"message: (run|job)\.error", MEDIA_JS)


def test_adding_a_source_says_that_nothing_is_created():
    assert texts("mAddFolder") == ["PC-Ordner als Quelle aufnehmen", "Add a PC folder as a source"]
    assert texts("mAddFolderHint")[0] == "Nimmt einen vorhandenen Ordner zusätzlich in die Quellenliste auf. Legt nichts an."
    assert '"aria-describedby": "m-add-hint"' in MEDIA_JS and 'id: "m-add-hint" }, t("mAddFolderHint")' in MEDIA_JS


def test_the_order_is_only_explained_by_the_name_where_it_comes_from_it():
    assert all(text.count(".") == 1 for text in texts("mDateUnreliableHint") + texts("mOrderFromName"))
    assert 'const byName = data?.sort === "auto" && data.scheme;' in MEDIA_JS
    assert MEDIA_JS.count('t("mOrderFromName")') == 1 and MEDIA_JS.count('t("mDateUnreliableHint")') == 2  # dateHint only


def test_previews_to_be_made_leave_connections_free_in_step_2():
    at_once = int(re.search(r"const TILES_AT_ONCE = (\d+);", MEDIA_JS).group(1))
    assert 1 <= at_once <= 3  # of the 6 a browser has per host
    step2 = MEDIA_JS[MEDIA_JS.index("function renderPickLists()"):MEDIA_JS.index("- step 3: overview")]
    assert "entryThumb(" not in step2 and step2.count("distThumb(item)") == 4
    assert "turn: file.thumb ? null : [data.path, file.name, file.size, file.mtime]" in step2


def test_texts_of_folder_tiles():
    for key in ("mParentFolder", "mMediaCount", "mMediaCountOne", "mCounting", "mAtLeast", "mAtLeastHint", "crumbsHidden"):
        assert texts(key)
    assert texts("mParentFolder")[0] == "Übergeordneter Ordner"
    assert texts("mAtLeast")[0].startswith("mindestens ")


def test_network_folders_are_shown_as_not_allowed():
    assert texts("mNotAllowed") == ["nicht erlaubt (Netzwerkpfad)", "not allowed (network path)"]
    assert 'if (s.allowed === false) return t("mNotAllowed");' in MEDIA_JS
    assert all("{name}" in text for text in texts("mRemoveNotAllowed"))


def test_missing_previews_can_be_continued():
    assert texts("mPreviewsResume") == ["Vorschauen fortsetzen", "Continue previews"]
    assert re.search(r"prevResume\.hidden = !\(source\?\.connected && source\.index && .*p\.missing\.count > 0\);", MEDIA_JS)


def test_drives_look_for_phones_as_often_as_the_media_area():
    assert "const PHONES_MS = POLL_IDLE_MS * SOURCES_EVERY;" in APP_JS and "setTimeout(resolve, PHONES_MS)" in APP_JS
    for script in (APP_JS, MEDIA_JS):  # one place for both numbers: ui.js
        assert re.search(r"^import \{ POLL_IDLE_MS, SOURCES_EVERY, .*\./ui\.js", script, re.MULTILINE)
        assert not re.search(r"const (POLL_IDLE_MS|SOURCES_EVERY)\b", script)
