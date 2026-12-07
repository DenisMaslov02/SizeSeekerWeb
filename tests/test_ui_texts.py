"""Error codes the UI shows must have a text in both languages (there is no JavaScript runner here)."""

import re

import pytest

from sizeseekerweb.app import STATIC_DIR
from sizeseekerweb.media_preview import SOURCE_GONE

MEDIA_JS = (STATIC_DIR / "media.js").read_text(encoding="utf-8")
I18N_JS = (STATIC_DIR / "i18n.js").read_text(encoding="utf-8")


def error_texts() -> dict[str, str]:
    block = re.search(r"const ERROR_TEXTS = \{(.*?)\};", MEDIA_JS, re.DOTALL).group(1)
    return dict(re.findall(r'(\w+): "(\w+)"', block))


@pytest.mark.parametrize("code", [SOURCE_GONE, "device_busy", "device_error", "cache_locked", "ffmpeg_missing",
                                  "insufficient_space"])
def test_codes_of_runs_and_jobs_are_translated(code):
    key = error_texts()[code]
    texts = re.findall(rf'^    {key}: "(.+)",$', I18N_JS, re.MULTILINE)
    assert len(texts) == 2 and texts[0] != texts[1]  # German and English


def test_errors_of_runs_and_jobs_are_never_shown_raw():
    assert "runError(run.error)" in MEDIA_JS and "runError(job.error)" in MEDIA_JS
    assert not re.search(r"message: (run|job)\.error", MEDIA_JS)
