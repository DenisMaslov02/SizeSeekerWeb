"""The open media page when ffmpeg is found after all.

The server looks for ffmpeg again when it was found but did not run (TOOLS_AGAIN in media_preview.py). The tiles,
the poll and the stills of the details run as they are in media.js, by node, in the small page of
test_source_back_ui.py; the new tries of pictures only faster. The server is a stand-in that answers as the real one
does without ffmpeg and once it is found.
"""

import re

from .test_layout_ui import function, js
from .test_source_back_ui import PAGE, constant, part
from .test_ui_texts import MEDIA_JS

DOM = PAGE[:PAGE.index("// ---- the server")]  # the page without a browser, ui.js and i18n.js


def between(start: str, end: str) -> str:
    """media.js from ``start`` up to ``end``."""
    begin = MEDIA_JS.index(start)
    return MEDIA_JS[begin:MEDIA_JS.index(end, begin)]


DELAYS = [int(ms) // 200 for ms in re.findall(r"\d+", constant("RETRY_DELAYS").split("//")[0])]

FASTER = f"""
// ---- the new tries of media.js, only faster
const RETRY_DELAYS = {DELAYS};
const RETRY_TICK_MS = 2;
const RETRY_GIVEN_UP_MS = 0; // given up tiles get one more try at every poll of a run of tiles, not every 30 s
const POLL_IDLE_MS = 4000, SOURCES_EVERY = 4; // ui.js
"""

SERVER = r"""
// ---- the server: pictures always, tiles and stills of a video only with ffmpeg
const innerHeight = 700;
const TILE = { w: 320, h: 240 }, STILL = { w: 640, h: 360 };
const server = {
  ffmpeg: false,
  noPreview: new Set(["kaputt.mp4"]), // no tile even with ffmpeg
  run: null, // the run of previews
  requests: [],
  tile(name) { // the error of GET /api/media/thumb, null for a tile
    if (!name.endsWith(".mp4")) return null;
    if (!server.ffmpeg) return "ffmpeg_missing";
    return server.noPreview.has(name) ? "no_preview" : null;
  },
  picture(src) {
    const [path, search] = src.split("?");
    if (path === "/api/media/frame") return STILL;
    return path === "/api/media/thumb" && server.tile(new URLSearchParams(search).get("path").split("/").pop()) === null ? TILE : null;
  },
};
const STATUS = { ffmpeg_missing: 503, no_preview: 404 };
async function api(method, url) {
  server.requests.push(`${method} ${url}`);
  const [path, search] = url.split("?");
  const params = new URLSearchParams(search);
  const fail = (code) => { throw new ApiError(code, STATUS[code], code); };
  if (path === "/api/media/index") return { build: null };
  if (path === "/api/media/previews") return { run: server.run, pending: [], job: null, missing: null, ffmpeg: server.ffmpeg, cache: { bytes: 0, files: 0 } };
  if (path === "/api/media/thumb") {
    const code = server.tile(params.get("path").split("/").pop());
    if (code) fail(code);
    return {};
  }
  if (path === "/api/media/folder") {
    const files = FILES.map((f) => ({ ...f, duration: server.tile(f.name) === null && f.kind === "video" ? 12 : null }));
    return { source: "s", path: "DCIM", sort: "auto", folders: [], groups: [], files };
  }
  if (path === "/api/media/frames/job") return { job: null };
  if (path === "/api/media/frames") {
    if (!server.ffmpeg) fail("ffmpeg_missing");
    const frames = [0, 1, 2, 3, 4, 5].map((i) => `/api/media/frame?${new URLSearchParams({ source: "s", path: params.get("path"), i })}`);
    return { path: params.get("path"), available: true, count: 6, needs_transfer: false, size: null, estimated_seconds: null, duration: 12, frames };
  }
  throw new Error(`not expected: ${method} ${url}`);
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Lets every answer arrive, the "browser" load the pictures that were asked for and every new try that is due run. */
async function flush() {
  for (let round = 0, quiet = 0; quiet < 3; round++) {
    if (round > 2000) throw new Error("never quiet");
    await sleep(5);
    const busy = pending.size > 0 || retryJobs.size > 0 || retryTimer !== null || retryActive;
    for (const img of [...pending]) {
      pending.delete(img);
      if (!img.src) continue;
      server.requests.push(`IMG ${img.src}`);
      img.fire(server.picture(img.src) ? "load" : "error");
    }
    quiet = busy ? 0 : quiet + 1;
  }
}
"""

TAIL = r"""
// ---- the media area with a folder of two videos and a picture
const state = { sources: [{ id: "s", name: "Karte", type: "local", connected: true }], sourceId: "s", path: "DCIM", sort: "auto",
  previews: null, build: null, lastBuild: null, children: new Map(), selected: null };
let detailsSeq = 0, watchedSeq = 0, retryCounter = 0;
const shell = {
  root: { isConnected: true }, tiles: new Map(), failed: new Map(), noCover: new Map(), heads: new Map(), watching: null,
  details: el("aside", { class: "m-col m-details" }),
  ffmpegNote: el("p", { class: "warning m-note", role: "note", hidden: true }, "mFfmpegMissing"), cacheText: el("span"),
  pollSeq: 0, polls: 0, retriedAt: 0,
};
const updateIndexBox = () => {}, updatePreviewBox = () => {}, loadSources = async () => {}, loadFolder = () => {};
const basket = { load() {}, has: () => false };
const basketKey = (source, path) => `${source}\u0000${path}`;
const addButton = () => el("button"), syncTile = () => {}, recordingText = () => "", pictureLoaded = () => {};
const video = (name) => ({ name, kind: "video", size: 5, thumb: false, duration: null });
let FILES = [{ name: "a.jpg", kind: "image", size: 5, thumb: false, duration: null }, video("b.mp4"), video("c.mp4")];
const gallery = el("ul", { class: "m-grid" });
document.body.append(shell.ffmpegNote, gallery, shell.details);

/** The folder as the gallery shows it, then what the browser and the first poll do with it. */
const openFolder = async (files = FILES) => {
  FILES = files;
  const data = { source: "s", path: "DCIM", sort: "auto", files, folders: [], groups: [] };
  shell.tiles.clear();
  gallery.replaceChildren(...files.map((file) => tile({ data, source: state.sources[0], offline: false }, file)));
  await flush();
  await pollOnce();
};
const pollOnce = async () => { await poll(); clearTimeout(shell.pollTimer); await flush(); };
/** "Vorschauen fortsetzen": a run of tiles for the source, as the polls see it. */
const runOfTiles = async () => {
  for (const done of [0, 1, 2]) {
    server.run = { source: "s", state: "running", stage: "tiles", done, total: 3, started_at: 7 };
    await pollOnce();
  }
  server.run = { source: "s", state: "done", stage: "stills", done: 3, total: 3, started_at: 7 };
  await pollOnce();
};
const images = () => [...shell.tiles.values()].map((ref) => ref.open.querySelector("img"));
const pictures = () => Object.fromEntries([...shell.tiles.values()].map((ref) => {
  const img = ref.open.querySelector("img");
  return [ref.file.name, img.classList.contains("loaded") ? "loaded" : img.classList.contains("failed") ? "symbol" : "waiting"];
}));
const durations = () => Object.fromEntries([...shell.tiles.values()].map((ref) => [ref.file.name, ref.dur.hidden ? "" : ref.dur.textContent]));
const tilesAsked = (mark, name) => server.requests.slice(mark).filter((r) => r.includes("/api/media/thumb?") && r.includes(name));
const found = async () => { server.ffmpeg = true; await pollOnce(); };
"""


def page() -> str:
    """media.js as far as the tiles, the poll and the stills need it, in the page above."""
    consts = [constant(name) for name in ("TEMPORARY_ERRORS", "POLL_BUSY_MS", "FRAME_COUNT", "ERROR_TEXTS")]
    consts.append(re.search(r"^const running = .*\n", MEDIA_JS, re.MULTILINE).group(0))
    helpers = [function(name) for name in (
        "relPath", "query", "thumbUrl", "clock", "errorText", "runError", "poll", "updateNotes",
        "picture", "fileRef", "tile", "retryFailed", "retryCovers", "refreshFolderInPlace",
    )]
    # the tiles' pictures and their new tries, with everything in between
    retries = between("/**\n * Picture of a tile/row/basket entry", "/** ``turn``: the picture may have to be made first")
    return "\n".join([DOM, FASTER, SERVER, *consts, *helpers, retries, part("details", "enlarged view"), TAIL])


def run(steps: str):
    return js(f"{page()}\n(async () => {{\n{steps}\n}})().catch((err) => {{ console.error(err.stack); process.exit(1); }});")


# ---------------------------------------------------------------- the tiles
def test_without_ffmpeg_a_video_tile_is_asked_for_once_more_and_then_stays_a_symbol():
    # as in 1.3.0: once more to learn why it failed, then never again, also not by the polls or a run of tiles
    seen = run("""
        await openFolder();
        const first = { a: tilesAsked(0, "a.jpg").length, b: tilesAsked(0, "b.mp4").length };
        const mark = server.requests.length;
        await pollOnce(); await runOfTiles(); await pollOnce();
        done({ first, pictures: pictures(), note: !shell.ffmpegNote.hidden, again: tilesAsked(mark, ".mp4") });""")
    assert seen == {"first": {"a": 1, "b": 2}, "pictures": {"a.jpg": "loaded", "b.mp4": "symbol", "c.mp4": "symbol"},
                    "note": True, "again": []}


def test_video_tiles_get_their_pictures_once_ffmpeg_is_found():
    seen = run("""
        await openFolder();
        const before = pictures(), shown = images();
        let mark = server.requests.length;
        await found(); // the poll sees ffmpeg
        const after = pictures(), note = !shell.ffmpegNote.hidden;
        const asked = { a: tilesAsked(mark, "a.jpg").length, b: tilesAsked(mark, "b.mp4").length, c: tilesAsked(mark, "c.mp4").length };
        const same = images().every((img, i) => img === shown[i] && img.isConnected);
        mark = server.requests.length;
        await runOfTiles(); // "Vorschauen fortsetzen"
        done({ before, after, note, asked, same, run: { pictures: pictures(), durations: durations(), asked: tilesAsked(mark, "") } });""")
    assert seen["before"] == {"a.jpg": "loaded", "b.mp4": "symbol", "c.mp4": "symbol"}
    assert seen["after"] == {"a.jpg": "loaded", "b.mp4": "loaded", "c.mp4": "loaded"}
    assert seen["note"] is False and seen["same"] is True  # the tiles that are shown, not drawn again
    assert seen["asked"] == {"a": 0, "b": 2, "c": 2}  # the answer once more, then the picture
    assert seen["run"] == {"pictures": seen["after"], "durations": {"a.jpg": "", "b.mp4": "0:12", "c.mp4": "0:12"}, "asked": []}


def test_a_video_without_a_preview_is_asked_for_once_when_ffmpeg_is_found():
    seen = run("""
        await openFolder([...FILES, video("kaputt.mp4")]);
        let mark = server.requests.length;
        await found();
        const once = tilesAsked(mark, "kaputt.mp4");
        mark = server.requests.length;
        await pollOnce(); await runOfTiles(); await pollOnce();
        done({ once: once.map((r) => r.split(" ")[0]), pictures: pictures(), again: tilesAsked(mark, ".mp4") });""")
    assert seen == {"once": ["GET"], "again": [],
                    "pictures": {"a.jpg": "loaded", "b.mp4": "loaded", "c.mp4": "loaded", "kaputt.mp4": "symbol"}}


def test_tiles_of_a_folder_left_meanwhile_are_not_asked_for():
    seen = run("""
        await openFolder();
        await openFolder([FILES[0]]); // another folder, with a picture only
        const mark = server.requests.length;
        await found();
        done(tilesAsked(mark, ".mp4"));""")
    assert seen == []


def test_nothing_is_asked_for_while_ffmpeg_is_not_found():
    seen = run("""
        await openFolder();
        const mark = server.requests.length;
        for (let i = 0; i < 5; i++) await pollOnce();
        done(server.requests.slice(mark).filter((r) => !r.startsWith("GET /api/media/index") && !r.startsWith("GET /api/media/previews")));""")
    assert seen == []


# ---------------------------------------------------------------- the stills of the open details
STILLS = r"""
        const box = el("div", { class: "m-details-media" });
        shell.details.append(el("span", { "data-info": "duration" }, "–"), box);
        const details = (name) => {
          const sel = { entry: { source: "s", path: `DCIM/${name}`, name, kind: "video" }, file: video(name), folderPath: "DCIM", wish: null };
          const seq = ++detailsSeq;
          loadFrames(sel, box, seq);
        };
        const framesAsked = (mark) => server.requests.slice(mark).filter((r) => r.startsWith("GET /api/media/frames?"));
        await pollOnce();
"""


def test_stills_of_the_open_details_come_by_themselves_once_ffmpeg_is_found():
    seen = run(STILLS + """
        details("b.mp4"); await flush();
        const before = box.textContent;
        let mark = server.requests.length;
        await found();
        const stills = box.querySelectorAll("img").length, asked = framesAsked(mark).length;
        const duration = shell.details.querySelector("[data-info=duration]").textContent;
        mark = server.requests.length;
        await pollOnce(); await runOfTiles();
        done({ before, stills, duration, asked, again: framesAsked(mark).length });""")
    assert seen == {"before": "mFfmpegMissing", "stills": 6, "duration": "0:12", "asked": 1, "again": 0}


def test_stills_of_details_no_longer_shown_are_not_asked_for():
    seen = run(STILLS + """
        details("b.mp4"); await flush();
        detailsSeq++; // closed, or other details
        const mark = server.requests.length;
        await found();
        done({ asked: framesAsked(mark), shown: box.textContent });""")
    assert seen == {"asked": [], "shown": "mFfmpegMissing"}
