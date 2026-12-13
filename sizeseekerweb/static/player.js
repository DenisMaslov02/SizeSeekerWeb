// Watching videos: the buttons in the details, the player over the page and the default program of Windows.
// A video on a phone has to be transferred first. media.js follows that job (watchJob) and tells the buttons about
// it, which then do what the user asked for. Nothing is changed on the phone or on a drive.
import { formatDuration, formatSize, t } from "./i18n.js";
import { api, el, icon, showToast } from "./ui.js";
import { buttonState, playbackProblem } from "./player_rules.js";

const OPENED_MS = 2000; // until its player is seen, Windows is not asked again for the same video
const DOUBLE_CLICK_MS = 500; // the second click on "Play" would already land beside the video
const TOAST_MS = 3500;

let player = null; // the open one: { dialog, close, tell }
const opening = new Set(); // videos Windows was asked to open just now

const fileQuery = ({ source, path }) => new URLSearchParams({ source, path }).toString();

function tell(message, isError = false) {
  (player?.dialog.open ? player.tell : showToast)(message, isError); // the close event may still be to come
}

async function openInWindows({ source, path }) {
  const key = fileQuery({ source, path });
  if (opening.has(key)) return;
  opening.add(key);
  try {
    await api("POST", "/api/media/open", { source, path });
  } catch (err) {
    opening.delete(key);
    throw err;
  }
  setTimeout(() => opening.delete(key), OPENED_MS);
  tell(t("mOpened"));
}

// ------------------------------------------------------------------ buttons in the details
/**
 * The buttons for the video ``sel`` (the selected file of media.js) and the line below them. ``sel.wish`` stays
 * until the transfer is over, also when the details are drawn again: "play" or "open".
 * ``current()``: are these details still shown? ``watch()`` shows the progress of the job.
 */
export function videoButtons(sel, { errorText, current, watch }) {
  const file = { source: sel.entry.source, path: sel.entry.path };
  let info = null; // last answer of GET /play
  let error = null; // why there is none
  let job = null; // the job for this video, while it is going on
  let asking = false;
  const explain = (err) => (err.code === "not_found" ? t("mVideoMissing") : errorText(err));
  const button = (name, label, what) => el("button", { class: "btn", type: "button", "aria-describedby": "m-play-note", onclick: () => click(what) }, icon(name), t(label));
  const play = button("play", "mPlay", "play");
  const open = button("player", "mOpenWindows", "open");
  const note = el("p", { class: "m-status-note m-play-note", id: "m-play-note", "aria-live": "polite" });

  function sync() {
    const { usable, note: key } = buttonState({ info, code: error && (error.code ?? "unknown"), job, wish: sel.wish });
    const text = key === "error" ? explain(error)
      : key ? t(key, { size: formatSize(info?.size), time: formatDuration(info?.estimated_seconds ?? 0) }) : "";
    if (note.textContent !== text) note.textContent = text;
    const focused = [play, open].includes(document.activeElement);
    for (const node of [play, open]) {
      node.disabled = !usable;
      node.title = usable ? "" : text;
    }
    if (focused && !usable) document.getElementById("m-details-title")?.focus(); // a disabled button loses the focus
  }

  async function load() {
    const [answer, err] = await api("GET", `/api/media/play?${fileQuery(file)}`).then((a) => [a, null], (e) => [null, e]);
    if (!current()) return;
    [info, error] = [answer, err];
    sync();
  }

  /** The source may be back, also when it was gone too shortly for the list of sources to notice. */
  function retry() {
    if (error) load();
  }

  /** False if the video is still on the phone. */
  async function now(what) {
    if (what === "play") {
      info = await api("GET", `/api/media/play?${fileQuery(file)}`);
      if (!current()) return true; // another file was opened meanwhile
      if (info.ready) openPlayer(sel.entry, { explain, opener: play });
      return info.ready;
    }
    try {
      await openInWindows(file);
    } catch (err) {
      if (err.code === "not_transferred") return false;
      throw err;
    }
    return true;
  }

  async function click(what) {
    if (asking) return;
    if (sel.wish) { // on its way already
      sel.wish = what;
      sync();
      return;
    }
    asking = true;
    try {
      if (await now(what)) return;
      const { ready } = await api("POST", "/api/media/play", file);
      if (!current()) return;
      if (ready) {
        await now(what);
      } else {
        sel.wish = what;
        sync();
        watch();
      }
    } catch (err) {
      tell(explain(err), true);
      if (current()) load();
    } finally {
      asking = false;
    }
  }

  /** The job of the server went on; ``step`` is what jobStep made of it. */
  function follow(next, { show, fulfil, over }) {
    const wish = sel.wish;
    job = over ? null : next;
    if (fulfil || over) sel.wish = null; // it comes true once
    sync();
    if (fulfil && wish === "play") openPlayer(sel.entry, { explain, opener: play });
    else if (fulfil) openInWindows(file).catch((err) => tell(explain(err), true));
    else if (wish && next && over && show === "frames") tell(t("mNotTransferred"), true); // the other ways to end are shown instead of the stills
    if (fulfil || over) load();
  }

  sync();
  load();
  return { nodes: [play, open], note, load, retry, follow };
}

// ------------------------------------------------------------------ the player
export function closePlayer() {
  player?.close();
}

function openPlayer(entry, { explain, opener }) {
  closePlayer();
  const openedAt = performance.now();
  let playing = true; // what the video says after it was stopped does not count
  const video = el("video", { controls: true, playsinline: true, src: `/api/media/video?${fileQuery(entry)}` });
  const frame = el("div", { class: "m-lb-frame" }, video);
  const windows = (extra = "") => el("button", { class: `btn ${extra}`, type: "button", onclick: elsewhere }, icon("player"), t("mOpenWindows"));
  const small = windows("small");
  const title = el("p", { class: "m-lb-caption", id: "m-player-title" }, entry.name);
  const close = el("button", { class: "btn icon-btn m-lb-close", type: "button", "aria-label": t("mClosePlayer"), title: t("mClosePlayer"), onclick: () => dialog.close() }, icon("close"));
  const toast = el("div", { class: "toast", role: "status", hidden: true }); // the one of the page is behind the dialog
  const dialog = el(
    "dialog",
    { class: "m-lightbox m-player", "aria-labelledby": "m-player-title" },
    close,
    el("div", { class: "m-lb-stage" }, el("div", { class: "m-lb-figure" }, frame, el("div", { class: "m-player-foot" }, title, small))),
    toast,
  );

  async function elsewhere() {
    video.pause();
    try {
      await openInWindows(entry);
    } catch (err) {
      tell(explain(err), true);
    }
  }

  /** Without this the browser keeps the connection to the server, also when the video is no longer in the page. */
  function stop() {
    playing = false;
    video.pause();
    video.removeAttribute("src");
    video.load();
  }

  function fail(problem, err = null) {
    stop();
    small.hidden = true;
    const button = problem.elsewhere ? windows() : null;
    frame.replaceChildren(el("div", { class: "m-player-problem", role: "alert" }, el("p", {}, problem.text === "error" ? explain(err) : t(problem.text)), button));
    (button ?? close).focus();
  }

  video.addEventListener("loadedmetadata", () => {
    if (!playing) return;
    if (video.videoWidth) video.style.setProperty("--ratio", video.videoWidth / video.videoHeight);
    else fail(playbackProblem({ info: { ready: true } })); // only the sound would play, without any error
  });
  video.addEventListener("error", async () => {
    if (!playing) return;
    playing = false;
    const mediaError = video.error?.code;
    const [info, err] = await api("GET", `/api/media/play?${fileQuery(entry)}`).then((a) => [a, null], (e) => [null, e]);
    if (dialog.isConnected) fail(playbackProblem({ mediaError, info, code: err && (err.code ?? "unknown") }), err);
  });

  // closed by a click that begins and ends beside the video, not by one that leaves its controls
  const beside = (node) => Boolean(node) && !node.closest("video, button, .m-player-foot, .m-player-problem, .toast");
  let pressed = null;
  dialog.addEventListener("pointerdown", (event) => (pressed = event.target));
  dialog.addEventListener("click", (event) => {
    if (beside(pressed) && beside(event.target) && performance.now() - openedAt > DOUBLE_CLICK_MS) dialog.close();
  });

  const end = () => {
    if (!dialog.isConnected) return;
    player = null;
    stop();
    dialog.remove();
    // the browser gave the focus back already, without scrolling the page as focus() may do
    if (opener.isConnected && document.activeElement !== opener) opener.focus();
  };
  dialog.addEventListener("close", end);
  player = {
    dialog,
    close() {
      dialog.close();
      end(); // the event comes later
    },
    tell(message, isError) {
      toast.textContent = message;
      toast.className = isError ? "toast error" : "toast";
      toast.hidden = false;
      clearTimeout(tell.timer);
      tell.timer = setTimeout(() => (toast.hidden = true), TOAST_MS);
    },
  };
  document.body.append(dialog);
  dialog.showModal();
  video.focus();
  video.play().catch(() => {}); // not allowed: the controls are there; not possible: see "error"
}
