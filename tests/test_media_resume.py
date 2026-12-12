"""Missing tiles are made by the running app itself, without ever starting the same run over and over."""

import logging
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from sizeseekerweb import __main__ as main_module
from sizeseekerweb import wpd
from sizeseekerweb.app import create_app
from sizeseekerweb.media_index import MediaIndexManager
from sizeseekerweb.media_preview import UNPLUGGED_AFTER, PreviewManager, PreviewsBusyError

from .conftest import BASE_URL, PORT, WRITE_HEADERS
from .test_media_index import index_folder, phone_registry
from .test_media_preview import (  # noqa: F401
    FAKE_TOOLS,
    FakeRunner,
    FlakyPhone,
    gallery,
    previews_for,
    put,
)


class Phone(FlakyPhone):
    """60 photos; ``gate`` stops a run at its first photo, ``storage`` False: not unlocked yet."""

    def __init__(self, number=1, **kwargs):
        super().__init__(**kwargs)
        self.id = f"mtp-{number:016x}"
        self.gate_run, self.in_run, self.storage = None, threading.Event(), True

    def space(self):
        return (1000, 400) if self.storage else (None, None)

    def open(self):
        if self.gate_run is not None:
            self.in_run.set()
            self.gate_run.wait(10)
        return super().open()


@pytest.fixture
def setup(tmp_path):
    """``plugged``: the phones connected right now. Both are indexed, without any tile."""
    phones = [Phone(1), Phone(2)]
    plugged = list(phones)
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, plugged))
    previews = previews_for(media)
    for phone in phones:
        media.start(phone.id)
        media.wait()
    runs = []
    real = previews._start

    def start(source_id):
        run = real(source_id)
        runs.append(source_id)
        return run

    previews._start = start
    s = SimpleNamespace(a=phones[0], b=phones[1], plugged=plugged, media=media, previews=previews, runs=runs, now=0.0)
    previews.clock = lambda: s.now
    yield s
    for phone in phones:
        if phone.gate_run is not None:
            phone.gate_run.set()
    previews.stop_watching()
    previews.cancel()
    previews.wait()


def look(s, times=1) -> list[str]:
    """``times`` looks of the watcher, each followed by the end of what it started; the runs started."""
    before = len(s.runs)
    for _ in range(times):
        s.previews.resume()
        s.previews.wait()
    return s.runs[before:]


def replug(s, phone) -> None:
    s.plugged.remove(phone)
    assert look(s, UNPLUGGED_AFTER) == []
    s.plugged.append(phone)


def hold(phone) -> threading.Event:
    phone.gate_run = threading.Event()
    phone.in_run.clear()
    return phone.gate_run


def tiles(s, phone) -> int:
    return 60 - s.previews._missing(phone, s.previews.cache.keys(), s.previews.cache.failures())[0]


# ---------------------------------------------------------------- what is missing
def test_goes_on_where_the_last_start_stopped(setup):
    s = setup
    s.plugged.remove(s.b)
    for i in range(25):
        s.previews.thumb(s.a.id, f"DCIM/p{i:02}.jpg")
    s.a.calls.clear()
    assert look(s) == [s.a.id]
    run = s.previews.status()["run"]
    assert (run["state"], run["done"], run["made"]) == ("done", 60, 35)
    assert len(s.a.calls) == 35  # the others were not read again
    assert look(s, 5) == []


def test_sources_go_one_after_the_other_visible_and_queued(setup):
    s = setup
    gate = hold(s.a)
    assert s.previews.resume() == [s.a.id, s.b.id]
    status = s.previews.status()
    assert status["run"]["source"] == s.a.id and status["pending"] == [s.b.id]
    gate.set()
    s.previews.wait()
    assert s.runs == [s.a.id, s.b.id] and tiles(s, s.a) == tiles(s, s.b) == 60


def test_failed_tiles_and_videos_without_ffmpeg_are_not_missing(media, gallery):  # noqa: F811
    previews = previews_for(media)
    source_id = index_folder(media, gallery)
    assert previews.resume() == [source_id]
    previews.wait()
    assert previews.status()["run"]["made"] == 2  # jpg and THM; the heic failed, two videos need ffmpeg
    again = previews_for(media)  # the next start of the app
    assert again.resume() == [] and again.run is None
    with_ffmpeg = previews_for(media, FAKE_TOOLS, FakeRunner())
    assert with_ffmpeg.resume() == [source_id]
    with_ffmpeg.wait()
    assert with_ffmpeg.status()["run"]["made"] == 2


def test_missing_tiles_are_found_without_asking_for_every_file(setup, monkeypatch):
    s = setup
    s.previews.cache.set_failure("x", "y")
    opened = []
    real = s.previews.cache._db
    monkeypatch.setattr(s.previews.cache, "_db", lambda write: opened.append(write) or real(write))
    monkeypatch.setattr(s.previews.cache, "has", lambda key: pytest.fail("asked for a single file"))
    monkeypatch.setattr(s.previews, "_start_next", lambda: None)
    assert s.previews.resume() == [s.a.id, s.b.id]
    assert opened == [False]
    s.previews.pending.clear()


def test_sources_are_never_indexed_automatically(tmp_path):
    phone = Phone()
    media = MediaIndexManager(tmp_path / "data", phone_registry(tmp_path, [phone]))
    previews = previews_for(media)
    assert previews.resume() == [] and media.build is None and previews.run is None


def test_an_unreadable_index_does_not_stop_the_others(setup):
    s = setup
    put(s.media.base / s.a.id / "index.sqlite", b"no database at all")
    assert look(s) == [s.b.id]


# ---------------------------------------------------------------- no endless runs
def delete(phone, *numbers) -> None:
    """Photos deleted on the phone since it was indexed: errors that are not remembered."""
    phone.listings = [replace(listing, files=[f for f in listing.files if int(f.object_id[1:]) not in numbers])
                      for listing in phone.listings]


def test_temporary_errors_do_not_start_the_run_again(setup):
    s = setup
    delete(s.a, *range(5, 60))
    delete(s.b, 7)
    assert look(s) == [s.a.id, s.b.id]
    assert tiles(s, s.a) == 5 and tiles(s, s.b) == 59
    s.now += 3600
    assert look(s, 10) == []
    replug(s, s.a)
    assert look(s, 5) == [s.a.id]  # once more for plugging in, for this one only


# ---------------------------------------------------------------- a phone that delivers nothing
def later(s, seconds) -> list[str]:
    """The runs started within this time, with a look every 20 seconds."""
    runs = []
    for _ in range(int(seconds / 20)):
        s.now += 20
        runs += look(s)
    return runs


def test_a_phone_in_trouble_is_tried_again_by_itself(setup):
    s = setup
    s.plugged.remove(s.b)
    s.a.dead_at = 10
    assert look(s) == [s.a.id]
    run = s.previews.status()["run"]
    assert (run["state"], run["error"], run["done"], run["made"]) == ("error", "device_error", 30, 10)
    assert s.previews.cache.failures() == set()
    assert later(s, 40) == []
    s.a.dead = False
    assert later(s, 40) == [s.a.id] and tiles(s, s.a) == 60
    assert later(s, 3600) == []


def test_retries_come_less_and_less_often_and_end(setup):
    s = setup
    s.plugged.remove(s.b)
    s.a.dead = True
    started = []
    begin = s.now
    for _ in range(400):  # more than two hours
        started += [s.now - begin for _ in look(s)]
        s.now += 20
    assert started == [0, 60, 360, 1260]
    s.a.calls.clear()
    replug(s, s.a)
    assert look(s) == [s.a.id] and later(s, 60) == [s.a.id]  # plugged in: from the beginning
    assert s.previews.cache.failures() == set()


def test_a_phone_in_trouble_that_cannot_be_opened_is_tried_again_too(setup):
    s = setup
    s.plugged.remove(s.b)
    s.a.dead = True
    assert look(s) == [s.a.id]
    s.a.unplugged = True  # listed, but opening fails
    assert later(s, 60) == [s.a.id] and s.previews.status()["run"]["error"] == "source_disconnected"
    s.a.unplugged = s.a.dead = False
    assert later(s, 300) == [s.a.id] and tiles(s, s.a) == 60


def test_cancelling_ends_planned_retries(setup):
    s = setup
    s.a.dead = True
    assert look(s) == [s.a.id, s.b.id]
    assert s.previews.cancel() is True and s.previews.cancel() is False
    s.a.dead = False
    assert later(s, 3600) == []


def test_cancelling_a_retry_ends_it_for_good(setup):
    s = setup
    s.plugged.remove(s.b)
    s.a.dead = True
    look(s)
    gate = hold(s.a)
    s.now += 60
    assert s.previews.resume() == [s.a.id] and s.a.in_run.wait(5)
    assert s.previews.cancel() is True
    gate.set()
    s.previews.wait()
    assert s.previews.status()["run"]["state"] == "cancelled"
    s.a.dead = False
    s.runs.clear()
    assert later(s, 3600) == [] and s.runs == []


def test_no_retry_after_clearing_the_cache(setup):
    s = setup
    s.a.dead = True
    look(s)
    s.previews.clear_cache()
    s.a.dead = False
    assert later(s, 3600) == []


def test_phone_that_cannot_be_opened_is_tried_once(setup):
    s = setup
    s.plugged.remove(s.b)
    s.a.unplugged = True  # listed, but opening fails
    assert look(s, 10) == [s.a.id]
    assert s.previews.status()["run"]["error"] == "source_disconnected"


# ---------------------------------------------------------------- plugging in
def test_goes_on_when_a_source_is_plugged_in(setup):
    s = setup
    s.plugged.clear()
    assert look(s, 3) == []
    s.plugged.append(s.b)
    assert look(s, 3) == [s.b.id]


def test_one_failed_device_list_is_not_unplugging(setup):
    s = setup
    s.a.broken, s.a.hidden = {"p00"}, True
    assert look(s) == [s.a.id, s.b.id]
    for _ in range(4):
        s.plugged.remove(s.a)
        assert look(s) == []
        s.plugged.append(s.a)
        assert look(s) == []


def test_unplugged_during_the_run_and_plugged_in_at_once(setup):
    s = setup
    s.plugged.remove(s.b)
    s.a.unplug_at = 30
    assert look(s) == [s.a.id] and tiles(s, s.a) == 30
    s.a.unplugged, s.a.unplug_at = False, None  # back before the next look
    assert look(s, 3) == [s.a.id] and tiles(s, s.a) == 60


def test_locked_phone_is_waited_for(setup):
    s = setup
    s.plugged.remove(s.b)
    s.a.storage = False
    assert look(s, 3) == []
    s.a.storage = True
    assert look(s, 3) == [s.a.id]


def test_source_gone_when_its_turn_comes(setup):
    s = setup
    gate = hold(s.a)
    s.previews.resume()
    s.plugged.remove(s.b)
    gate.set()
    s.previews.wait()
    assert s.runs == [s.a.id] and s.previews.pending == []
    s.plugged.append(s.b)
    assert look(s, 3) == [s.b.id]


# ---------------------------------------------------------------- cancelling
def cancel_both(s) -> None:
    """Cancelled while a runs and b waits."""
    gate = hold(s.a)
    s.previews.resume()
    assert s.a.in_run.wait(5) and s.previews.pending == [s.b.id]
    assert s.previews.cancel() is True
    gate.set()
    s.previews.wait()
    assert s.previews.status()["run"]["state"] == "cancelled" and s.runs == [s.a.id]
    s.runs.clear()


def test_cancelled_sources_stay_cancelled(setup):
    s = setup
    cancel_both(s)
    assert look(s, 5) == []
    replug(s, s.a)
    replug(s, s.b)
    assert look(s, 5) == []
    restarted = previews_for(s.media)  # the next start of the app
    assert restarted.resume() == [s.a.id, s.b.id]
    restarted.wait()


def test_cancelling_does_not_affect_other_sources(setup):
    s = setup
    s.plugged.remove(s.b)
    gate = hold(s.a)
    s.previews.resume()
    assert s.previews.cancel() is True
    gate.set()
    s.previews.wait()
    s.runs.clear()
    s.plugged.append(s.b)
    assert look(s, 3) == [s.b.id]


def test_starting_by_hand_ends_the_cancellation_of_that_source(setup):
    s = setup
    cancel_both(s)
    s.a.unplug_at = 30
    s.previews.start(s.a.id)
    s.previews.wait()
    assert tiles(s, s.a) == 30
    s.a.unplugged, s.a.unplug_at = False, None
    assert look(s, 3) == [s.a.id] and tiles(s, s.a) == 60  # goes on by itself again, b does not


def test_a_refused_start_does_not_end_the_cancellation(setup):
    s = setup
    cancel_both(s)
    gate = hold(s.a)
    s.previews.start(s.a.id)
    with pytest.raises(PreviewsBusyError):
        s.previews.start(s.b.id)
    gate.set()
    s.previews.wait()
    s.runs.clear()
    assert look(s, 3) == []


def test_indexing_again_ends_the_cancellation(setup):
    s = setup
    cancel_both(s)
    s.previews.auto = True
    s.b.unplug_at = 30
    s.media.start(s.b.id)
    s.media.wait()
    deadline = time.time() + 10
    while not s.runs and time.time() < deadline:  # started by the index thread
        time.sleep(0.01)
    s.previews.wait()
    assert s.runs == [s.b.id] and tiles(s, s.b) == 30
    s.b.unplugged, s.b.unplug_at = False, None
    assert look(s, 3) == [s.b.id] and tiles(s, s.b) == 60 and tiles(s, s.a) == 0


def test_cancelling_during_a_look_counts(setup, monkeypatch):
    s = setup
    real = s.previews._missing

    def missing(*args):
        s.previews.cancel()
        return real(*args)

    monkeypatch.setattr(s.previews, "_missing", missing)
    assert s.previews.resume() == [] and s.previews.run is None and s.previews.pending == []


# ---------------------------------------------------------------- "Vorschauen fortsetzen"
def cancel_after(s, phone, count) -> None:
    """The user cancels the run of ``phone`` after ``count`` tiles."""
    real = s.previews._ensure_thumb

    def ensure(*args):
        if len([c for c in phone.calls if c[0] == "thumbnail"]) == count:
            s.previews.cancel()
            return "cancelled"
        return real(*args)

    s.previews._ensure_thumb = ensure
    s.previews.start(phone.id)
    s.previews.wait()
    s.previews._ensure_thumb = real
    assert s.previews.status()["run"]["state"] == "cancelled" and tiles(s, phone) == count


def test_a_cancelled_run_is_continued_without_making_tiles_again(setup, manager, index, settings, scan_roots):
    s = setup
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots, s.media), base_url=BASE_URL)

    def missing(source_id):
        return client.get("/api/media/previews", params={"source": source_id}).json()["missing"]

    assert missing(s.a.id) == {"source": s.a.id, "count": 60, "tiles": 60, "stills": 0}
    cancel_after(s, s.a, 25)
    assert missing(s.a.id) == {"source": s.a.id, "count": 35, "tiles": 35, "stills": 0} and missing(s.b.id)["count"] == 60
    stamps = {f.name: f.stat().st_mtime_ns for f in s.previews.cache.folder.glob("*.jpg")}
    s.a.calls.clear()
    r = client.post("/api/media/previews", json={"source": s.a.id}, headers=WRITE_HEADERS)
    assert r.status_code == 202
    s.previews.wait()
    assert len([c for c in s.a.calls if c[0] == "thumbnail"]) == 35
    assert len(stamps) == 25 and all((s.previews.cache.folder / n).stat().st_mtime_ns == t for n, t in stamps.items())
    assert missing(s.a.id) == {"source": s.a.id, "count": 0, "tiles": 0, "stills": 0}
    assert client.get("/api/media/previews").json()["missing"] is None  # nobody asked


def test_nothing_is_offered_while_something_is_going_on(setup):
    s = setup
    gate = hold(s.a)
    s.previews.start(s.a.id)
    assert s.previews.missing(s.a.id) is None and s.previews.missing(s.b.id) is None
    gate.set()
    s.previews.wait()
    s.previews.pending.append(s.b.id)
    assert s.previews.missing(s.b.id) is None
    s.previews.pending.clear()
    s.media.build = SimpleNamespace(finished=False, description={"id": s.b.id})
    assert s.previews.missing(s.b.id) is None and s.previews.missing(s.a.id) == 0
    s.media.build = None
    assert s.previews.missing(s.b.id) == 60
    for source_id in ("vol-deadbeef", "../evil", "mtp-" + "f" * 16):
        assert s.previews.missing(source_id) is None


def test_what_is_missing_follows_every_change(setup):
    s = setup
    assert s.previews.missing(s.a.id) == 60
    s.previews.thumb(s.a.id, "DCIM/p00.jpg")  # made by looking at it
    assert s.previews.missing(s.a.id) == 59
    s.previews.cache.set_failure(s.previews._item(s.a.id, "DCIM/p01.jpg").key("thumb"), "none")
    assert s.previews.missing(s.a.id) == 58
    s.previews.clear_cache()
    assert s.previews.missing(s.a.id) == 60
    s.a.listings[1].files.pop()
    s.media.start(s.a.id)
    s.media.wait()
    assert s.previews.missing(s.a.id) == 59


def test_asking_again_costs_nothing_and_never_opens_the_phone(setup, monkeypatch):
    s = setup
    for phone in (s.a, s.b):
        monkeypatch.setattr(phone, "open", lambda: pytest.fail("opened the phone"))
        monkeypatch.setattr(phone, "space", lambda: pytest.fail("asked the phone"))
    monkeypatch.setattr(s.media.provider, "sources", lambda: pytest.fail("looked for sources"))
    read, listed = [], []
    files, keys = s.media.media_files, s.previews.cache.keys
    monkeypatch.setattr(s.media, "media_files", lambda source_id: read.append(source_id) or files(source_id))
    monkeypatch.setattr(s.previews.cache, "keys", lambda: listed.append(1) or keys())
    for _ in range(5):
        assert s.previews.missing(s.a.id) == 60 and s.previews.missing(s.b.id) == 60
    assert read == [s.a.id, s.b.id] and len(listed) == 2
    s.previews.cache.set_failure("of another file", "none")
    for _ in range(5):
        assert s.previews.missing(s.a.id) == 60
    assert len(read) == 2 and len(listed) == 3  # the cache again, the index not


def test_files_without_a_possible_preview_are_not_offered(media, gallery):  # noqa: F811
    previews = previews_for(media)
    source_id = index_folder(media, gallery)
    assert previews.missing(source_id) == 3  # two videos need ffmpeg
    previews.start(source_id)
    previews.wait()
    assert previews.missing(source_id) == 0  # the heic failed
    assert previews_for(media, FAKE_TOOLS, FakeRunner()).open_previews(source_id) == (2, 3)  # and all stills


# ---------------------------------------------------------------- clearing the cache, other work
def test_clearing_the_cache_does_not_fill_it_again(setup):
    s = setup
    assert look(s) == [s.a.id, s.b.id]
    s.previews.clear_cache()
    assert look(s, 5) == [] and tiles(s, s.a) == 0


def test_clearing_the_cache_before_the_first_look(setup):
    s = setup
    s.previews.clear_cache()
    assert look(s, 5) == []
    replug(s, s.a)
    assert look(s, 3) == [s.a.id]


def test_does_not_look_while_something_is_going_on(setup, monkeypatch):
    s = setup
    asked = []
    real = s.media.provider.sources
    monkeypatch.setattr(s.media.provider, "sources", lambda: asked.append(1) or real())
    s.media.build = SimpleNamespace(finished=False, description={"id": s.a.id})
    assert s.previews.resume() == []
    s.media.build = None
    s.previews.job = SimpleNamespace(finished=False)
    assert s.previews.resume() == []
    s.previews.job = None
    assert asked == []
    gate = hold(s.a)
    s.previews.start(s.a.id)
    asked.clear()
    assert s.previews.resume() == [] and asked == []
    gate.set()
    s.previews.wait()
    s.runs.clear()
    assert look(s) == [s.b.id]  # afterwards it goes on


def test_a_waiting_source_that_is_being_indexed_is_not_started(setup):
    s = setup
    gate = hold(s.a)
    s.previews.resume()
    s.media.build = SimpleNamespace(finished=False, description={"id": s.b.id})
    gate.set()
    s.previews.wait()
    assert s.runs == [s.a.id]
    s.media.build = None  # e.g. indexing was cancelled
    s.runs.clear()
    assert look(s, 3) == [s.b.id]


# ---------------------------------------------------------------- the watcher itself
def watchers() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name == "sizeseeker-preview-watch"]


def test_nothing_is_watched_until_the_app_says_so(tmp_path, manager, index, settings, scan_roots):
    def asked():
        pytest.fail("looked for phones")

    registry = phone_registry(tmp_path, [])
    registry._phones = registry._drives = asked
    media = MediaIndexManager(tmp_path / "data", registry)
    create_app(PORT, manager, index, settings, scan_roots, media)
    assert isinstance(media.previews, PreviewManager) and watchers() == []


def test_watcher_starts_survives_errors_and_stops(setup, monkeypatch, caplog):
    s = setup
    real, looks = s.previews.resume, []

    def resume():
        looks.append(1)
        if len(looks) < 4:
            raise RuntimeError("no list")
        return real()

    monkeypatch.setattr(s.previews, "resume", resume)
    s.previews.watch(interval=0.01)
    s.previews.watch(interval=0.01)
    assert len(watchers()) == 1
    deadline = time.time() + 20
    while (len(s.runs) < 2 or s.previews.pending or not s.previews.run.finished) and time.time() < deadline:
        time.sleep(0.01)
    assert s.runs == [s.a.id, s.b.id] and tiles(s, s.b) == 60
    s.previews.stop_watching()
    while watchers() and time.time() < deadline:
        time.sleep(0.01)
    assert watchers() == []
    assert len([r for r in caplog.records if "could not look" in r.getMessage()]) == 1


def test_resumed_run_in_the_api(setup, manager, index, settings, scan_roots):
    s = setup
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots, s.media), base_url=BASE_URL)
    gate = hold(s.a)
    s.previews.resume()
    status = client.get("/api/media/previews").json()
    assert (status["run"]["source"], status["run"]["total"]) == (s.a.id, 60) and status["pending"] == [s.b.id]
    assert client.delete("/api/media/previews", headers=WRITE_HEADERS).json() == {"cancelled": True}
    gate.set()
    s.previews.wait()
    assert client.get("/api/media/previews").json()["run"]["state"] == "cancelled" and look(s, 3) == []
    s.a.gate_run = None
    r = client.post("/api/media/previews", json={"source": s.a.id}, headers=WRITE_HEADERS)
    assert r.status_code == 202
    s.previews.wait()
    assert tiles(s, s.a) == 60


def test_main_starts_and_stops_the_watcher(monkeypatch):
    import uvicorn

    events = []

    class Server:
        def __init__(self, config):
            self.started = False

        def run(self):
            self.started = True
            time.sleep(0.2)

    previews = SimpleNamespace(watch=lambda: events.append("watch"), stop_watching=lambda: events.append("stop"))
    transfers = SimpleNamespace(clean_up_in_background=lambda: events.append("clean up"))
    app = SimpleNamespace(state=SimpleNamespace(media=SimpleNamespace(previews=previews, transfers=transfers)))
    monkeypatch.setattr(main_module, "setup_logging", lambda to_console: None)
    monkeypatch.setattr(main_module, "running_instance", lambda port: False)
    monkeypatch.setattr(main_module, "port_free", lambda port: True)
    monkeypatch.setattr(uvicorn, "Config", lambda *args, **kwargs: None)
    monkeypatch.setattr(uvicorn, "Server", Server)
    monkeypatch.setattr("sizeseekerweb.app.create_app", lambda port: app)
    monkeypatch.setattr("sizeseekerweb.app.scan_on_start", lambda app: False)
    assert main_module.main(["--no-browser", "--no-tray"]) == 0
    assert events == ["watch", "clean up", "stop"]


# ---------------------------------------------------------------- the device list
@pytest.fixture
def devices(monkeypatch):
    """The real list_devices() over fake COM calls."""
    state = SimpleNamespace(ids=["id1"], list_error=None, open_error=None)

    def device_ids(_manager):
        if state.list_error:
            raise state.list_error
        return state.ids

    class Device:
        def device_properties(self):
            return {"protocol": "MTP: 1.00", "model": "M", "serial": "1", "name": "Phone"}

        def space(self):
            return 10, 5

        def close(self):
            pass

    def device(_device_id):
        if state.open_error:
            raise state.open_error
        return Device()

    fake_api = SimpleNamespace(PortableDeviceManager=None, IPortableDeviceManager=None)
    monkeypatch.setattr(wpd, "_api", lambda: (None, None, fake_api, None))
    monkeypatch.setattr(wpd, "_init_thread", lambda: None)
    monkeypatch.setattr(wpd, "_create", lambda cls, interface: SimpleNamespace(RefreshDeviceList=lambda: None))
    monkeypatch.setattr(wpd, "_device_ids", device_ids)
    monkeypatch.setattr(wpd, "_manager_string", lambda mgr, method, device_id: "Phone")
    monkeypatch.setattr(wpd, "Device", device)
    monkeypatch.setattr(wpd, "_last_devices", [])
    monkeypatch.setattr(wpd, "_reported", {})
    monkeypatch.setattr(wpd, "LIST_WAIT", 0.05)
    return state


def test_a_failed_device_list_is_not_remembered(devices, caplog):
    [phone] = wpd.list_devices()
    devices.list_error = OSError("RPC")
    assert wpd.list_devices() == [] and wpd.list_devices() == []
    assert len(caplog.records) == 1  # not every few seconds
    held, done = threading.Event(), threading.Event()

    def transfer():
        with wpd.LOCK:
            held.set()
            done.wait(5)

    worker = threading.Thread(target=transfer)
    worker.start()
    try:
        assert held.wait(5)
        assert wpd.list_devices() == [phone]  # busy for long: still the phone, not the failed list
    finally:
        done.set()
        worker.join()


def test_a_phone_that_is_busy_stays_in_the_list_until_it_is_unplugged(devices, caplog):
    caplog.set_level(logging.INFO)
    [phone] = wpd.list_devices()
    assert phone.is_mtp
    devices.open_error = OSError("in use by another program")
    assert wpd.list_devices() == [phone] and wpd.list_devices() == [phone]
    assert len(caplog.records) == 1 and caplog.records[0].exc_info
    devices.ids = []
    assert wpd.list_devices() == []
    devices.ids = ["id1"]
    [unknown] = wpd.list_devices()  # plugged in again, cannot be opened: nothing is known about it
    assert not unknown.is_mtp
    devices.open_error = None
    assert wpd.list_devices() == [phone]
