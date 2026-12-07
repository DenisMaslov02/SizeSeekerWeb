"""Error codes the UI shows must have a text in both languages (there is no JavaScript runner here)."""

import re

import pytest

from sizeseekerweb.app import STATIC_DIR
from sizeseekerweb.media_preview import DEVICE_FAILED, INDEX_OUTDATED, SOURCE_GONE

MEDIA_JS = (STATIC_DIR / "media.js").read_text(encoding="utf-8")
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
