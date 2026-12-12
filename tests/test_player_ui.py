"""Watching videos in the page: texts in both languages, and the rules in player_rules.js, run by node."""

import json
import re
import shutil
import subprocess

import pytest

from sizeseekerweb.app import STATIC_DIR
from sizeseekerweb.media_api import OPEN_ERRORS

from .test_ui_texts import I18N_JS, MEDIA_JS, error_texts, texts

PLAYER_JS = (STATIC_DIR / "player.js").read_text(encoding="utf-8")
RULES_JS = (STATIC_DIR / "player_rules.js").read_text(encoding="utf-8")
NODE = shutil.which("node")
FILE = {"source": "phone", "path": "DCIM/a.mp4"}


def js(expression: str):
    """The value of a JavaScript expression that uses player_rules.js."""
    if NODE is None:
        pytest.skip("node not found")
    source = f"{RULES_JS}\nconsole.log(JSON.stringify({expression}));"
    done = subprocess.run([NODE, "--input-type=module", "-"], input=source.encode("utf-8"), capture_output=True, timeout=30)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    return json.loads(done.stdout)


def job(state, **more) -> dict:
    return {**FILE, "state": state, "play": True, "playable": False, "error": None, **more}


# ---------------------------------------------------------------- texts
def test_every_text_is_there_in_both_languages():
    keys = set(re.findall(r'"(m[A-Z]\w+)"', PLAYER_JS + RULES_JS)) | {"mFramesStopped", "mVideoFailed", "mVideoLocked"}
    assert {"mPlay", "mOpenWindows", "mPlayTransfer", "mPlayUnsupported", "mPlayWaiting", "mOpenWaiting"} <= keys
    for key in keys:
        german, english = texts(key)
        assert set(re.findall(r"\{\w+\}", german)) == set(re.findall(r"\{\w+\}", english)), key


def test_words_of_the_order():
    assert texts("mPlay") == ["Abspielen", "Play"]
    assert texts("mOpenWindows") == ["Im Windows-Player öffnen", "Open in Windows player"]
    assert texts("mPlayUnsupported")[0] == "Dieses Video kann der Browser nicht abspielen."


def test_every_reason_why_a_video_is_not_played_or_opened_has_a_text():
    codes = {"not_transferred", "wrong_kind", "source_disconnected", "index_outdated", "not_indexed",
             "frames_job_running", "insufficient_space", *OPEN_ERRORS} - {"not_found"}
    assert {"open_failed", "unsupported"} <= codes <= error_texts().keys()
    assert all(texts(error_texts()[code]) for code in codes)
    assert 'err.code === "not_found" ? t("mVideoMissing")' in PLAYER_JS  # says which file


def test_progress_tells_megabytes_and_percent():
    for text in texts("mFramesTransferring"):
        assert set(re.findall(r"\{(\w+)\}", text)) == {"done", "total", "percent"}


def test_names_of_files_never_become_html():
    assert "innerHTML" not in PLAYER_JS + MEDIA_JS and "insertAdjacentHTML" not in PLAYER_JS + MEDIA_JS


# ---------------------------------------------------------------- what the details do about a job
def step(a_job, wish=None) -> tuple:
    answer = js(f"jobStep({json.dumps(a_job)}, {json.dumps(FILE)}, {json.dumps(wish)})")
    return answer["show"], answer["fulfil"], answer["over"]


def test_a_wish_comes_true_as_soon_as_the_video_is_there():
    assert step(job("pending"), "play") == step(job("transferring"), "play") == ("progress", False, False)
    assert step(job("rendering", playable=True), "play") == ("progress", True, False)
    assert step(job("done", playable=True), "open") == ("frames", True, True)


def test_the_video_counts_before_what_became_of_the_stills():
    assert step(job("cancelled", playable=True), "play") == ("stopped", True, True)
    assert step(job("error", playable=True, error="x"), "play") == ("frames_failed", True, True)


def test_nothing_opens_without_a_wish_or_without_the_video():
    for state in ("rendering", "done", "cancelled", "error"):
        assert step(job(state, playable=True))[1] is False
    assert step(job("cancelled"), "play") == ("cancelled", False, True)
    assert step(job("error"), "play") == ("video_failed", False, True)
    assert step(job("error", play=False), None) == ("frames_failed", False, True)  # only its LRV was transferred


def test_the_job_of_another_file_is_none_of_our_business():
    for other in (None, job("transferring", path="DCIM/b.mp4"), job("done", playable=True, source="card")):
        assert step(other, "play") == ("frames", False, True)


# ---------------------------------------------------------------- the buttons
def buttons(**given) -> tuple:
    answer = js(f"buttonState({json.dumps(given)})")
    return answer["usable"], answer["note"]


def test_buttons_tell_what_comes_first():
    assert buttons() == buttons(info={"ready": True, "needs_transfer": False}) == (True, None)
    phone = {"ready": False, "needs_transfer": True}
    assert buttons(info=phone) == (True, "mPlayTransfer")
    assert buttons(info=phone, wish="play") == (True, "mPlayWaiting")
    assert buttons(info=phone, wish="open") == (True, "mOpenWaiting")
    assert buttons(info=phone, job=job("transferring")) == (True, None)  # its progress is shown
    assert buttons(info=phone, job=job("transferring", play=False)) == (True, "mPlayTransfer")  # only for the stills


def test_buttons_are_off_with_a_reason():
    assert buttons(code="source_disconnected") == (False, "error")
    assert buttons(code="offline") == (True, None)  # the app does not answer: it may be back with the next click


# ---------------------------------------------------------------- why a video does not play
def problem(**given) -> tuple:
    answer = js(f"playbackProblem({json.dumps(given)})")
    return answer["text"], answer["elsewhere"]


def test_the_format_is_only_blamed_if_the_server_has_the_video():
    ready = {"ready": True}
    assert problem(mediaError=4, info=ready) == problem(mediaError=3, info=ready) == problem(info=ready) == ("mPlayUnsupported", True)
    assert problem(mediaError=4, code="index_outdated") == ("error", False)
    assert problem(mediaError=4, info={"ready": False}) == ("mNotTransferred", False)
    assert problem(mediaError=2, info=ready) == ("mPlayBroken", True)


# ---------------------------------------------------------------- what can only be looked at as text
def test_a_closed_player_lets_go_of_the_video():
    stop = re.search(r"  function stop\(\) \{(.*?)\n  \}", PLAYER_JS, re.DOTALL).group(1)
    assert re.findall(r"playing = false|pause|removeAttribute|load", stop) == ["playing = false", "pause", "removeAttribute", "load"]
    end = re.search(r"  const end = \(\) => \{(.*?)\n  \};", PLAYER_JS, re.DOTALL).group(1)
    assert "stop();" in end and "opener.focus()" in end


def test_leaving_closes_the_player_and_forgets_the_wish():
    leave = re.search(r'window\.addEventListener\("hashchange", \(\) => \{(.*?)\n\}\);', MEDIA_JS, re.DOTALL).group(1)
    assert "closePlayer();" in leave and "wish = null" in leave
    assert "closePlayer();" in re.search(r"function leaveDetails\(\) \{(.*?)\n\}", MEDIA_JS, re.DOTALL).group(1)
    assert "closePlayer();" in re.search(r"function buildShell\(\) \{(.*?)\n\}", MEDIA_JS, re.DOTALL).group(1)  # another language


def test_only_the_sound_is_not_playing():
    assert re.search(r'"loadedmetadata".*?if \(video\.videoWidth\).*?else fail\(', PLAYER_JS, re.DOTALL)


def test_the_copy_is_not_said_to_be_deleted_at_once():
    assert "wieder gelöscht" not in texts("mFramesTransferHint")[0] and "deleted" not in texts("mFramesTransferHint")[1]
    assert I18N_JS.count("mFramesTransferHint:") == 2
