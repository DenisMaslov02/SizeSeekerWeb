// Media area ("Medien"): step 1 "Sammeln" - sources, folder tree, gallery,
// details with stills, enlarged view and the collecting basket; step 2
// "Verteilen" - a target folder for each collected file, where folders can be
// created and renamed. Step 3 "Übersicht & Ausführen" is in transfer.js, watching videos in player.js.
import { formatDuration, formatNumber, formatPercent, formatSize, formatTime, getLang, t } from "./i18n.js";
import { POLL_IDLE_MS, SOURCES_EVERY, api, bar, el, filesText, fill, icon, keepFocus, reveal, showCrumbs, showToast } from "./ui.js";
import { basket, basketKey, movedPath } from "./basket.js";
import { closePlayer, videoButtons } from "./player.js";
import { jobStep } from "./player_rules.js";
import { buildTransfer, planChanged, showTransfer, sourcesChanged, targetRenamed } from "./transfer.js";
import { FITTED, NOTCH, clamped, doubleClickZoom, fitted, isDrag, keepsAim, maxZoom, needsOriginal, partAt, refitted, swappedRatio, wheelFactor, zoomed } from "./zoom_rules.js";

const view = document.getElementById("view");

const POLL_BUSY_MS = 1000;
const RETRY_GIVEN_UP_MS = 30000; // while previews are being made, given up tiles get one more try this often
const RETRY_DELAYS = [1000, 2000, 4000, 8000, 16000]; // before each new try of a picture that failed for now
const RETRY_TICK_MS = 500;
const TEMPORARY_ERRORS = ["device_busy", "device_error", "cache_locked", "offline"]; // the phone answers one request at a time
const TILES_AT_ONCE = 3; // step 2: previews that may have to be made first; the browser has 6 connections, the others stay free
const FRAME_COUNT = 6;
const SOURCES_HREF = "#/media"; // the list of sources
const TOKENS_FRESH_MS = 25 * 60 * 1000; // a little less than the server keeps preview tokens of target files

// State that survives navigation inside the media area (and language switches).
const state = {
  sources: [],
  sourcesJson: "",
  sourceId: null, // the opened source; null while the list of sources is shown
  path: "",
  last: null, // { source, path } opened last: where step 1 leads back to
  sort: "auto",
  mode: "grid",
  folder: null, // last /api/media/folder answer for sourceId + path
  children: new Map(), // "source\0path" -> subfolders (from folder answers)
  expanded: new Map(), // source id -> Set of open folder paths
  selected: null, // { entry, file, folderPath, wish } shown in the details panel; wish: see player.js
  previews: null, // last /api/media/previews answer
  basketOpen: false, // in small windows, where the basket is a bar at the bottom
  basketFolded: false, // in wide windows: a narrow bar, see noteBasket
  basketEmpty: null, // as it was seen last; null: the stored basket is not known yet
  build: null, // last build status of /api/media/index
  lastBuild: null, // finished build worth a note
  dist: {
    picked: new Set(), // basket keys selected for a target folder
    anchor: null, // where a range with the shift key starts
    drag: null, // basket keys being dragged
    small: false, // basket shown as a narrow column
    drives: [], // last /api/drives answer
    drive: null, // root of the shown target drive, e.g. "D:\\"
    open: new Set(), // open folders of the target tree
    children: new Map(), // folder -> subfolders
    errors: new Map(), // folder -> why it could not be listed
    view: null, // target folder whose content is shown
    data: null, // last /api/media/browse answer for it
    summaries: new Map(), // folder -> /api/media/browse/summary answer, or { error }
    dataAt: 0,
    dataError: null,
    edit: null, // the name being typed: { kind: "new" | "rename", place: "tree" | "gallery", path, value, error }
  },
};

let shell = null; // DOM of the media area while it is shown
let look = null; // { driveCard, driveSpace } of app.js: sources to choose from look like the drives there
let folderSeq = 0;
let detailsSeq = 0;
let watchedSeq = 0; // the details (their detailsSeq) that show the progress of a job
let targetSeq = 0;
let retryCounter = 0;
let naming = false; // a folder is being created or renamed
const renames = []; // [old path, new path] of target folders, to notice one during a request

// ------------------------------------------------------------------ helpers
const running = (s) => Boolean(s) && ["pending", "running", "transferring", "rendering"].includes(s.state);

function relPath(folder, name) {
  return folder ? `${folder}/${name}` : name;
}

function mediaHref(sourceId, path = "") {
  const tail = path ? `/${path.split("/").map(encodeURIComponent).join("/")}` : "";
  return `#/media/${encodeURIComponent(sourceId)}${tail}`;
}

/** Step 1 where it was left; without a source yet, the list of sources. */
function collectHref() {
  return state.last ? mediaHref(state.last.source, state.last.path) : SOURCES_HREF;
}

function parseRoute(rest) {
  const parts = rest.split("/").filter(Boolean);
  if (parts[0] === "overview") return { step: "overview" };
  if (!parts.length) return { step: "collect", sourceId: null, path: "" };
  try {
    if (parts[0] === "distribute") return { step: "distribute", target: parts[1] ? decodeURIComponent(parts[1]) : null };
    return { step: "collect", sourceId: decodeURIComponent(parts[0]), path: parts.slice(1).map(decodeURIComponent).join("/") };
  } catch {
    return { step: "collect", sourceId: null, path: "" };
  }
}

function query(params) {
  return new URLSearchParams(params).toString();
}

function thumbUrl(source, path) {
  return `/api/media/thumb?${query({ source, path })}`;
}

function sourceById(id) {
  return state.sources.find((s) => s.id === id) || null;
}

/** Is the source of a basket entry gone? Until the sources are known, what the server said with the plan counts. */
function isOffline(entry) {
  return state.sourcesJson ? !sourceById(entry.source)?.connected : entry.connected === false;
}

/** 0:42, 12:05, 1:02:03 */
function clock(seconds) {
  if (seconds == null) return "";
  const s = Math.max(0, Math.round(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${m}:${sec}`;
}

function recordingText(file) {
  if (!file.group) return "";
  return `${t("mRecording", { n: String(file.recording).padStart(4, "0") })} · ${t("mPart", { part: file.part, parts: file.parts })}`;
}

const ERROR_TEXTS = {
  not_indexed: "mNotIndexed",
  source_disconnected: "mDisconnectedLong",
  not_cached: "mNotCached",
  index_outdated: "mIndexOutdated",
  file_missing: "mFileMissing",
  device_busy: "mDeviceBusy",
  device_error: "mDeviceError",
  cache_locked: "mCacheLocked",
  ffmpeg_missing: "mFfmpegMissing",
  frames_job_running: "mFramesBusy",
  previews_running: "mPreviewsBusy",
  media_index_running: "mIndexBusy",
  insufficient_space: "mNoSpace",
  data_drive_full: "mDataDriveFull",
  not_transferred: "mNotTransferred",
  open_failed: "mOpenFailed",
  unsupported: "mOpenUnsupported",
  wrong_kind: "mWrongKind",
};

function errorText(err) {
  return ERROR_TEXTS[err.code] ? t(ERROR_TEXTS[err.code]) : t("error", { message: err.message });
}

/** The ``error`` of a preview run or stills job: codes are translated, other texts stay as they are. */
function runError(error) {
  return Object.hasOwn(ERROR_TEXTS, error ?? "") ? t(ERROR_TEXTS[error]) : String(error ?? "");
}

function confirmDialog(text, okLabel) {
  return new Promise((resolve) => {
    const opener = document.activeElement;
    const id = `m-confirm-${Date.now()}`;
    const cancel = el("button", { class: "btn", type: "button" }, t("cancel"));
    const ok = el("button", { class: "btn primary", type: "button" }, okLabel);
    const dialog = el(
      "dialog",
      { class: "m-confirm", "aria-labelledby": id },
      el("div", { id }, text.split("\n").map((line) => el("p", {}, line))),
      el("div", { class: "actions" }, cancel, ok),
    );
    cancel.addEventListener("click", () => dialog.close("cancel"));
    ok.addEventListener("click", () => dialog.close("ok"));
    dialog.addEventListener("close", () => {
      dialog.remove();
      if (opener?.isConnected) opener.focus({ preventScroll: true });
      resolve(dialog.returnValue === "ok");
    });
    document.body.append(dialog);
    dialog.showModal();
    cancel.focus();
  });
}

// ------------------------------------------------------------------ entry
/** Called by the router for "#/media..." (``rest`` is what follows "#/media"; for ``drives`` see ``look``). */
export function renderMedia(rest, drives) {
  look = drives;
  const route = parseRoute(rest);
  if (!shell || !shell.root.isConnected || shell.lang !== getLang()) buildShell();
  const onward = document.activeElement === shell.toDistribute; // "Weiter zum Verteilen" goes with step 1
  showStep(route.step);
  if (route.step !== "collect") {
    renderCrumbs();
    document.title = `${t(route.step === "distribute" ? "mStepDistribute" : "mStepOverview")} – ${t("media")} – SizeSeekerWeb`;
    if (route.step === "distribute") {
      openDistribute(route.target);
      if (onward && !shell.dist.root.contains(document.activeElement)) firstControl(shell.dist.root)?.focus();
    }
    return;
  }
  if (route.sourceId) openFolder(route.sourceId, route.path);
  else openSources();
}

function buildShell() {
  const steps = [
    ["collect", collectHref(), "mStepCollect", 1],
    ["distribute", "#/media/distribute", "mStepDistribute", 2],
    ["overview", "#/media/overview", "mStepOverview", 3],
  ].map(([key, href, label, n]) => {
    const count = el("span", { class: "m-step-count", hidden: key === "overview" }); // there: the run that is going on
    const link = el("a", { class: "m-step", href, title: t(label), "data-step": key }, el("span", { class: "m-step-num" }, String(n)), el("span", { class: "m-step-label" }, t(label)), count);
    return { key, link, count };
  });
  const stepNav = el("nav", { class: "m-steps", "aria-label": t("mStepsLabel") }, steps.map((s) => s.link));

  // left: the list of sources with what belongs to it, or the opened source with its folder tree (see renderSources)
  const sourcesTitle = el("h2", { id: "m-sources-title", tabindex: "-1" });
  const sourceList = el("ul", { class: "m-source-list" });
  const refreshSources = el(
    "button",
    { class: "btn icon-btn small", type: "button", title: t("mRefreshSources"), "aria-label": t("mRefreshSources"), onclick: () => loadSources(true) },
    icon("refresh"),
  );
  const status = buildStatus();
  const sourceFacts = el("p", { class: "m-source-facts" });
  const changeSource = el("a", { class: "btn tiny m-change-source", href: SOURCES_HREF }, t("mChangeSource"));
  const tree = el("ul", { class: "m-tree" });
  const treeNav = el("nav", { "aria-label": t("mFolders") }, tree);
  const addInput = el("input", {
    class: "input", type: "text", id: "m-add-path", placeholder: t("mAddFolderPlaceholder"), autocomplete: "off", spellcheck: "false", "aria-describedby": "m-add-hint",
  });
  const addForm = el(
    "form",
    { class: "m-add-form", onsubmit: (event) => { event.preventDefault(); addFolder(addInput); } },
    el("label", { for: "m-add-path" }, t("mAddFolder")),
    el("p", { class: "m-add-hint", id: "m-add-hint" }, t("mAddFolderHint")),
    el("div", { class: "m-add-row" }, addInput, el("button", { class: "btn", type: "submit" }, icon("plus"), t("mAdd"))),
  );
  const ffmpegNote = el("p", { class: "warning m-note", role: "note", hidden: true }, t("mFfmpegMissing"));
  const cacheText = el("span", {});
  const cacheButton = el("button", { class: "btn small", type: "button", onclick: clearCache }, t("mCacheClear"));
  const cacheBox = el("div", { class: "m-cache" }, cacheText, cacheButton);
  const sourcesAside = el(
    "aside",
    { class: "m-col m-sources", "aria-labelledby": "m-sources-title" },
    el("div", { class: "m-col-head" }, sourcesTitle, changeSource, sourceFacts, refreshSources),
    status.root,
    sourceList,
    treeNav,
    addForm,
    ffmpegNote,
    cacheBox,
  );

  // middle: gallery
  const title = el("h1", { id: "m-folder-title", tabindex: "-1" });
  const upBox = el("div", { class: "actions" });
  const meta = el("p", { class: "meta" });
  const offline = el("p", { class: "warning m-note", role: "note", hidden: true });
  // one line also in a narrow gallery: there some words are only in the tooltips and for screen readers (see media.css)
  const word = (text) => el("span", { class: "m-tool-word" }, text);
  const gridButton = el("button", { type: "button", "aria-pressed": "true", title: t("mViewGrid"), onclick: () => setMode("grid") }, icon("grid"), word(t("mViewGrid")));
  const listButton = el("button", { type: "button", "aria-pressed": "false", title: t("mViewList"), onclick: () => setMode("list") }, icon("list"), word(t("mViewList")));
  const sortSelect = el(
    "select",
    { class: "input", id: "m-sort", title: t("sort") },
    [["auto", "mSortAuto"], ["name", "mSortName"], ["oldest", "mSortOldest"], ["newest", "mSortNewest"], ["size", "mSortSize"]]
      .map(([value, key]) => el("option", { value }, t(key))),
  );
  sortSelect.addEventListener("change", () => {
    state.sort = sortSelect.value;
    loadFolder({ keep: true });
  });
  const addAll = el("button", { class: "btn m-add-all", type: "button", title: t("mAddAllVideos"), "aria-label": t("mAddAllVideos"), onclick: addAllVideos },
    icon("plus"), el("span", {}, t("mAddAllVideosShort")), el("span", {}, t("mAddAllVideosTiny")));
  const toolbar = el(
    "div",
    { class: "toolbar m-toolbar" },
    el("div", { class: "m-seg", role: "group", "aria-label": t("mViewLabel") }, gridButton, listButton),
    el("label", { class: "m-sort", for: "m-sort" }, word(t("sort"))),
    sortSelect,
    addAll,
  );
  const chip = el("p", { class: "m-chip", hidden: true });
  const galleryBody = el("div", { class: "m-gallery-body" });
  const sourceTiles = el("ul", { class: "drives m-source-tiles", "aria-label": t("mSources") }); // in the body while nothing is opened
  const gallery = el(
    "section",
    { class: "m-gallery", "aria-labelledby": "m-folder-title" },
    el("div", { class: "m-gallery-head m-target-head" }, el("div", { class: "m-target-title" }, title, meta), upBox),
    offline,
    toolbar,
    chip,
    galleryBody,
  );

  // details (hidden until a file is picked)
  const details = el("aside", { class: "m-col m-details", "aria-labelledby": "m-details-title", hidden: true });

  // right: basket
  const basketTitle = el("h2", { id: "m-basket-title", tabindex: "-1" }, t("mBasket"));
  const basketCount = el("span", { class: "m-basket-count" });
  const basketEmpty = el("p", { class: "m-basket-empty" }, t("mBasketEmpty"));
  const basketList = el("ul", { class: "m-basket-list" });
  const basketSum = el("p", { class: "m-basket-sum" });
  const toDistribute = el("button", { class: "btn primary", type: "button", onclick: () => (location.hash = "#/media/distribute") }, t("mToDistribute"));
  const clearBasket = el("button", { class: "btn", type: "button", onclick: confirmClearBasket }, t("mBasketClear"));
  // small windows only: the basket is a bar at the bottom that opens upwards (see media.css)
  const basketBarSum = el("span", { class: "m-basket-bar-sum" });
  const basketToggle = el(
    "button",
    { class: "btn icon-btn small m-basket-toggle", type: "button", "aria-controls": "m-basket-body", "aria-label": t("mBasketShow"), title: t("mBasketShow"), onclick: () => setBasketOpen(!state.basketOpen) },
    icon("chevron"),
  );
  // wide windows only: the basket can be folded to a narrow bar, which is this button
  const basketFoldCount = el("span", { class: "m-basket-fold-count" });
  const basketFold = el(
    "button",
    { class: "btn icon-btn small m-basket-fold", type: "button", "aria-controls": "m-basket-body", onclick: () => { state.basketFolded = !state.basketFolded; syncBasketFold(); } },
    icon("basket"), basketFoldCount, icon("next", "icon m-basket-fold-arrow"),
  );
  const basketAside = el(
    "aside",
    { class: "m-col m-basket", "aria-labelledby": "m-basket-title" },
    el("div", { class: "m-col-head" }, basketTitle, basketCount, basketBarSum, basketToggle, basketFold),
    el(
      "div",
      { class: "m-basket-body", id: "m-basket-body" },
      basketEmpty,
      basketList,
      el("div", { class: "m-basket-foot" }, basketSum, toDistribute, clearBasket),
    ),
  );

  [sourcesAside, details, basketList].forEach(watchOverflow);
  const collect = el("div", { class: "m-layout" }, sourcesAside, gallery, details, basketAside);
  const dist = buildDistribute();
  const overview = buildTransfer({
    badge: steps[2].count, thumb: entryThumb, marks: entryMarks, isOffline, source: sourceById, collectHref, drives: () => state.dist.drives, loadDrives, watchOverflow,
  });

  const lightbox = buildLightbox();
  const root = el("div", { class: "media" }, stepNav, collect, dist.root, overview, lightbox.dialog);

  shell = {
    root, lang: getLang(), steps, collect, dist, overview, sourcesAside, sourcesTitle, sourceFacts, sourceList, status, tree, ffmpegNote, cacheText,
    onlyInList: [refreshSources, sourceList, addForm, cacheBox], onlyInSource: [sourceFacts, changeSource, treeNav, toolbar],
    title, upBox, meta, offline, gridButton, listButton, sortSelect, addAll, chip, galleryBody, sourceTiles,
    details, basketAside, basketCount, basketBarSum, basketToggle, basketFold, basketFoldCount, basketEmpty, basketList, basketSum, toDistribute, clearBasket, basketTitle, lightbox,
    tiles: new Map(), // basket key -> tile refs of the shown folder
    failed: new Map(), // basket key -> tile refs whose picture was given up for now
    noCover: new Map(), // <img> of a folder without a picture so far -> its address
    heads: new Map(), // recording key -> info line of its heading
    pollTimer: null, pollSeq: 0, polls: 0, retriedAt: 0,
    sourcesReady: null,
    watching: null, // buttons of the shown video, see player.js
  };
  closePlayer(); // it speaks the language before
  view.replaceChildren(root);
  view.focus({ preventScroll: true });

  sortSelect.value = state.sort;
  syncMode();
  setBasketOpen(state.basketOpen);
  renderSources();
  renderStepCounts();
  shell.sourcesReady = loadSources(true);
  const me = shell;
  basket.load().then(() => { // an empty one, or none that can be loaded, is no change
    noteBasket();
    if (me !== shell) return;
    syncBasketFold();
    syncBasketSmall();
  });
  me.sourcesReady.then(() => {
    if (me === shell && state.selected && me.details.hidden) renderDetails(); // e.g. after a language switch
  });
  if (state.previews) updateNotes(state.previews);
  poll();
}

/** Marks ``box``, a column or a list, while it has more than it can show (see media.css). */
function watchOverflow(box) {
  const look = () => box.classList.toggle("overflows", box.scrollHeight > box.clientHeight + 1);
  const sizes = new ResizeObserver(look);
  const observe = () => {
    sizes.disconnect();
    sizes.observe(box);
    for (const part of box.children) if (part.tagName !== "LI") sizes.observe(part); // entries only come and go
    look();
  };
  new MutationObserver(observe).observe(box, { childList: true });
  observe();
  return box;
}

function showStep(step) {
  if (shell.step && shell.step !== step) window.scrollTo(0, 0);
  shell.step = step;
  for (const s of shell.steps) {
    if (s.key === step) s.link.setAttribute("aria-current", "step");
    else s.link.removeAttribute("aria-current");
  }
  shell.collect.hidden = step !== "collect";
  shell.dist.root.hidden = step !== "distribute";
  showTransfer(step === "overview");
  if (step === "collect") renderBasket();
}

/** The first control in ``box`` that can be used (on the page and not switched off). */
function firstControl(box) {
  return [...box.querySelectorAll("a[href], button, input, select")].find((node) => !node.disabled && node.getClientRects().length) ?? null;
}

/** Redraws what the shown step displays of the basket. */
function renderBasketViews() {
  renderStepCounts();
  if (!shell.collect.hidden) {
    renderBasket();
  } else if (!shell.dist.root.hidden) {
    renderPickLists();
    renderTargets();
    renderTarget();
  }
}

function renderStepCounts() {
  const { count, assignedCount } = basket;
  for (const s of shell.steps) {
    if (s.key === "collect") {
      s.count.textContent = formatNumber(count);
      s.count.title = t("mBasketCount", { count: formatNumber(count) });
    } else if (s.key === "distribute") {
      s.count.textContent = `${formatNumber(assignedCount)}/${formatNumber(count)}`;
      s.count.title = t("mStepAssigned", { done: formatNumber(assignedCount), total: formatNumber(count) }, { done: assignedCount, total: count });
    }
  }
}

function renderCrumbs() {
  if (!state.sourceId || shell.collect.hidden) {
    showCrumbs();
    return;
  }
  const parts = state.path ? state.path.split("/") : [];
  showCrumbs([
    [sourceName(), mediaHref(state.sourceId)],
    ...parts.map((part, i) => [part, mediaHref(state.sourceId, parts.slice(0, i + 1).join("/"))]),
  ]);
}

// ------------------------------------------------------------------ sources
async function loadSources(force = false) {
  let list;
  try {
    list = await api("GET", "/api/media/sources");
  } catch (err) {
    if (force) showToast(t("error", { message: err.message }), true);
    return;
  }
  const json = JSON.stringify(list);
  if (!force && json === state.sourcesJson) return;
  const first = !state.sourcesJson;
  const online = (sources) => sources.filter((s) => s.connected).map((s) => s.id).join();
  const plugged = first || online(list) !== online(state.sources);
  const selected = state.selected?.entry.source; // the source of the open details
  const back = selected != null && !sourceById(selected)?.connected && list.some((s) => s.id === selected && s.connected);
  state.sources = list;
  state.sourcesJson = json;
  if (!shell?.root.isConnected) return;
  renderSources();
  renderCrumbs();
  if (state.sourceId && !shell.collect.hidden) syncTitle();
  updateIndexBox();
  if (state.previews) updatePreviewBox(state.previews);
  syncOffline();
  if (plugged) { // "Quelle nicht verbunden"
    renderBasketViews();
    sourcesChanged();
    shell.watching?.load();
    if (back) sourceBack(); // what the open details could not show without it
  }
}

function sourceKind(s) {
  if (s.type === "mtp") return { icon: "phone", label: t("mTypePhone") };
  if (s.kind === "folder") return { icon: "dir", label: t("mTypeFolder") };
  if (s.drive_type === "removable") return { icon: "usb", label: t("mTypeRemovable") };
  return { icon: "drive", label: t("mTypeDrive") };
}

const hasSpace = (s) => Boolean(s.connected && s.total && s.free != null); // not while a phone is locked

/** "Laufwerk · 1,2 TB frei von 2 TB" */
function kindAndSpace(s) {
  return [sourceKind(s).label, hasSpace(s) ? t("free", { free: formatSize(s.free), total: formatSize(s.total) }) : null].filter(Boolean).join(" · ");
}

/** Why a source cannot be read right now, or null. */
function sourceProblem(s) {
  if (s.allowed === false) return t("mNotAllowed");
  return s.connected ? null : t("mDisconnected");
}

/** What else there is to say about a source, the same in the list on the left and in the tiles. */
function sourceNotes(s) {
  const problem = sourceProblem(s);
  return [
    s.kind === "folder" ? el("small", {}, s.path) : null,
    el("small", {}, indexInfo(s)),
    problem ? el("small", { class: "m-offline" }, problem) : null,
    s.indexing ? el("small", { class: "m-busy" }, t("mIndexingShort")) : null,
  ];
}

/** The left column: all sources to choose from (then the middle shows them as well), or only the opened one. */
function renderSources() {
  const { sourcesAside, sourcesTitle } = shell;
  const choosing = !state.sourceId;
  const focused = sourcesAside.contains(document.activeElement);
  sourcesAside.classList.toggle("m-choosing", choosing);
  for (const node of shell.onlyInList) node.hidden = !choosing;
  for (const node of shell.onlyInSource) node.hidden = choosing;
  if (choosing) {
    sourcesTitle.textContent = t("mSources");
    renderSourceList();
    renderSourceTiles();
  } else {
    const s = sourceById(state.sourceId);
    const problem = s ? sourceProblem(s) : state.sourcesJson ? t("mUnknownSource") : null;
    sourcesTitle.textContent = sourceName();
    fill(
      shell.sourceFacts,
      s ? el("span", {}, icon(sourceKind(s).icon), kindAndSpace(s)) : null,
      s?.kind === "folder" ? el("span", {}, s.path) : null,
      problem ? el("span", { class: "m-offline" }, problem) : null,
    );
  }
  // what had the focus may belong to the other view
  const active = document.activeElement;
  if (focused && !(sourcesAside.contains(active) && active.getClientRects().length)) sourcesTitle.focus({ preventScroll: true });
}

/** Name of the opened source; the list of sources may take a moment. */
function sourceName() {
  return sourceById(state.sourceId)?.name ?? (state.sourcesJson ? state.sourceId : "…");
}

function renderSourceList() {
  keepFocus(shell.sourceList, () => {
    if (!state.sources.length) {
      shell.sourceList.replaceChildren(el("li", { class: "empty" }, t(state.sourcesJson ? "mNoSources" : "loading")));
      return;
    }
    shell.sourceList.replaceChildren(...state.sources.map((s) => {
      const link = el(
        "a",
        { class: `m-source${s.connected ? "" : " offline"}`, href: mediaHref(s.id), "data-focus": `src-${s.id}` },
        icon(sourceKind(s).icon, "icon m-source-icon"),
        el("span", { class: "m-source-text" }, el("strong", {}, s.name), el("small", {}, kindAndSpace(s)), sourceNotes(s)),
      );
      const refused = s.allowed === false; // there is nothing else to do with it: the button says so in words
      const remove = s.added
        ? el("button", {
          class: refused ? "btn small" : "btn icon-btn small", type: "button", title: t("mRemoveFolder", { name: s.name }), "aria-label": t("mRemoveFolder", { name: s.name }),
          "data-focus": `rm-${s.id}`, onclick: () => removeFolder(s),
        }, icon("close"), refused ? t("mRemove") : null)
        : null;
      return el("li", {}, el("div", { class: `m-source-item${refused ? " m-refused" : ""}` }, link, remove));
    }));
  });
}

function sourceTile(s) {
  const { icon: symbol, label } = sourceKind(s);
  const tile = look.driveCard(
    mediaHref(s.id), symbol, s.name, label,
    hasSpace(s) ? look.driveSpace(s.total - s.free, s.free, s.total) : null,
    el("span", { class: "m-source-notes" }, sourceNotes(s)),
  );
  tile.firstChild.dataset.focus = `tile-${s.id}`;
  tile.firstChild.classList.toggle("offline", !s.connected);
  return tile;
}

/** The sources in the middle. This runs again whenever one of them changes: tiles that are there already stay, and with them the focus. */
function renderSourceTiles() {
  const { sourceTiles, galleryBody, meta, title } = shell;
  meta.textContent = state.sources.length ? t("mPickSource") : "";
  if (!state.sources.length) {
    galleryBody.replaceChildren(el("p", { class: state.sourcesJson ? "empty" : "loading" }, t(state.sourcesJson ? "mNoSources" : "loading")));
    return;
  }
  const focused = sourceTiles.contains(document.activeElement);
  const shown = [...sourceTiles.children];
  const tiles = state.sources.map((s) => {
    const tile = sourceTile(s);
    const known = shown.find((li) => li.firstChild.dataset.focus === tile.firstChild.dataset.focus);
    if (!known) return tile;
    if (!known.isEqualNode(tile)) {
      known.firstChild.className = tile.firstChild.className;
      known.firstChild.replaceChildren(...tile.firstChild.childNodes);
    }
    return known;
  });
  if (tiles.length !== shown.length || tiles.some((tile, i) => tile !== shown[i])) keepFocus(sourceTiles, () => sourceTiles.replaceChildren(...tiles));
  if (sourceTiles.parentNode !== galleryBody) galleryBody.replaceChildren(sourceTiles);
  if (focused && !sourceTiles.contains(document.activeElement)) title.focus({ preventScroll: true }); // its source is gone
}

/** "#/media": all sources to choose from, nothing opened. */
function openSources() {
  folderSeq++; // late answers no longer count
  if (state.selected) leaveDetails();
  const changed = state.sourceId !== null;
  state.sourceId = null;
  state.path = "";
  state.folder = null;
  shell.tiles.clear();
  shell.failed.clear();
  shell.heads.clear();
  renderSources();
  renderCrumbs();
  updateIndexBox();
  if (state.previews) updatePreviewBox(state.previews);
  syncOffline();
  if (changed) {
    shell.sourcesAside.scrollTop = 0;
    window.scrollTo(0, 0);
  }
  shell.title.textContent = t("mStepCollect");
  shell.upBox.replaceChildren();
  document.title = `${t("media")} – SizeSeekerWeb`;
  shell.chip.hidden = true;
}

/** Remembers (or forgets) where step 1 leads back to. */
function setLast(last) {
  state.last = last;
  for (const link of [shell.steps.find((s) => s.key === "collect").link, ...shell.dist.backs]) link.href = collectHref();
}

async function addFolder(input) {
  const path = input.value.trim();
  if (!path) {
    input.focus();
    return;
  }
  let item;
  try {
    item = await api("POST", "/api/media/sources", { path });
  } catch (err) {
    const key = { invalid_path: "mPathInvalid", not_local: "mDistNotLocal", not_found: "mPathNotFound", unsupported_folder: "mPathUnsupported" }[err.code];
    showToast(key ? t(key) : t("error", { message: err.message }), true);
    return;
  }
  input.value = "";
  showToast(t("mFolderAdded"));
  await loadSources(true);
  location.hash = mediaHref(item.id);
}

async function removeFolder(source) {
  const question = source.allowed === false ? "mRemoveNotAllowed" : "mRemoveConfirm";
  if (!(await confirmDialog(t(question, { name: source.name }), t("mRemove")))) return;
  try {
    await api("DELETE", `/api/media/sources/${encodeURIComponent(source.id)}`);
  } catch (err) {
    showToast(errorText(err), true);
    return;
  }
  showToast(t("mRemoved"));
  for (const key of [...state.children.keys()]) if (key.startsWith(`${source.id}\u0000`)) state.children.delete(key);
  if (state.last?.source === source.id) setLast(null);
  await loadSources(true);
}

// ------------------------------------------------------------------ index + previews status
function buildStatus() {
  const idxSpin = el("span", { class: "mini-spinner", "aria-hidden": "true", hidden: true });
  const idxText = el("span", { class: "index-text" });
  const idxStart = el("button", { class: "btn tiny", type: "button", "data-focus": "idx-start", onclick: startIndex });
  const idxCancel = el("button", { class: "btn tiny", type: "button", hidden: true, "data-focus": "idx-cancel", onclick: () => api("DELETE", "/api/media/index").catch(() => {}).then(kickPoll) }, t("cancel"));
  const idxCounts = el("p", { class: "m-state-more", hidden: true });
  const idxCurrent = el("p", { class: "m-state-more m-current", hidden: true });
  const idxNote = el("p", { class: "m-status-note m-idx-note", role: "status", hidden: true });
  const prevSpin = el("span", { class: "mini-spinner", "aria-hidden": "true" });
  const prevText = el("span", { class: "index-text" });
  const prevCounts = el("p", { class: "m-state-more" });
  const prevBar = bar();
  const prevCancel = el("button", { class: "btn tiny", type: "button", "data-focus": "prev-cancel", onclick: () => api("DELETE", "/api/media/previews").catch(() => {}).then(kickPoll) }, t("cancel"));
  const prevLine = el("div", { class: "m-prev-line", hidden: true }, el("div", { class: "m-state" }, prevSpin, prevText, prevCancel), prevCounts, prevBar.node);
  const prevNote = el("p", { class: "m-status-note", role: "status", hidden: true });
  const prevResume = el("button", { class: "btn tiny m-prev-resume", type: "button", hidden: true, onclick: resumePreviews }, t("mPreviewsResume"));
  const idxLine = el("div", { class: "m-state" }, idxSpin, idxText, idxStart, idxCancel);
  const root = el(
    "div",
    { class: "m-status" },
    idxLine,
    idxCounts,
    idxCurrent,
    idxNote,
    prevLine,
    prevNote,
    prevResume,
  );
  return { root, idxLine, idxSpin, idxText, idxStart, idxCancel, idxCounts, idxCurrent, idxNote, prevSpin, prevText, prevCounts, prevBar, prevCancel, prevLine, prevNote, prevResume };
}

/** The lines above the folder tree are short, so that it starts far up and stays where it is: what is cut off or left out is in the tooltip. */
function setLine(node, text, full = text) {
  if (node.textContent !== text) node.textContent = text;
  if (node.title !== full) node.title = full;
}

/** The same for a result, which may take more lines. ``minor``: nothing went wrong, so it is cut off as well. */
function setNote(node, text, { full = text, minor = false } = {}) {
  setLine(node, text, full);
  node.classList.toggle("m-minor", minor);
  node.hidden = !text;
}

async function startIndex() {
  if (!state.sourceId) return;
  try {
    await api("POST", "/api/media/index", { source: state.sourceId });
    shell.buildBusy = true; // a small source may be done before the first poll
  } catch (err) {
    showToast(errorText(err), true);
  }
  kickPoll();
}

function indexInfo(source) {
  return source.index
    ? t("mIndexInfo", { files: formatNumber(source.index.files), time: formatTime(source.index.created_at) }, { files: source.index.files })
    : t("mIndexNone");
}

function updateIndexBox() {
  if (!shell) return;
  const s = shell.status;
  const b = state.build;
  const source = sourceById(state.sourceId);
  const busy = running(b);
  s.idxSpin.hidden = !busy;
  s.idxCancel.hidden = !busy;
  s.idxStart.hidden = busy || !source || source.allowed === false;
  s.idxLine.hidden = !busy && !source; // the list of sources only shows what is going on
  s.idxCounts.hidden = s.idxCurrent.hidden = !busy;
  if (busy) {
    setLine(s.idxText, t("mIndexRunning", { name: b.name }));
    setLine(s.idxCounts, t("mIndexProgress", { folders: formatNumber(b.folders), files: formatNumber(b.files), size: formatSize(b.bytes), elapsed: formatDuration(b.duration) }, { folders: b.folders, files: b.files }));
    setLine(s.idxCurrent, b.current ? `\u200E${b.current}\u200E` : "\u00a0", b.current ?? ""); // rtl ellipsis, like the scan view; keeps its line
    s.idxNote.hidden = true;
    return;
  }
  if (source) {
    const { index } = source;
    setLine(s.idxText, index ? t("mIndexShort", { files: formatNumber(index.files), time: formatTime(index.created_at) }, { files: index.files }) : t("mIndexNone"), indexInfo(source));
    s.idxStart.textContent = t(source.index ? "mIndexAgain" : "mIndexStart");
    s.idxStart.className = source.index ? "btn tiny" : "btn tiny primary";
    s.idxStart.disabled = !source.connected;
    s.idxStart.title = source.connected ? "" : t("mDisconnected");
  }
  const last = state.lastBuild;
  const notes = [];
  if (last && last.source === state.sourceId) {
    if (last.state === "done") notes.push(t("mIndexDone", { name: last.name, files: formatNumber(last.files), folders: formatNumber(last.folders), elapsed: formatDuration(last.duration) }, { files: last.files, folders: last.folders }));
    if (last.state === "cancelled") notes.push(t("indexCancelled"));
    if (last.state === "error") notes.push(t("indexFailed", { message: last.error }));
    if (last.errors) notes.push(t("mIndexErrors", { count: formatNumber(last.errors) }, { count: last.errors }));
  }
  setNote(s.idxNote, notes.join(" "), { minor: last?.state === "done" && !last.errors });
}

/** The tiles and stills that are still missing, e.g. after "Abbrechen"; those that are there are not made again. */
async function resumePreviews() {
  const me = shell;
  if (me.resuming) return; // not disabled meanwhile: the button would lose the focus
  me.resuming = true;
  try {
    await api("POST", "/api/media/previews", { source: state.sourceId });
    me.runBusy = me.tilesBusy = true; // a few tiles may be done before the first poll
  } catch (err) {
    showToast(errorText(err), true);
  }
  me.resuming = false;
  kickPoll();
}

function updatePreviewBox(p) {
  const { prevResume, prevCancel, prevLine } = shell.status;
  const active = document.activeElement;
  const source = sourceById(state.sourceId);
  // the server counts nothing while the source cannot be started: it is at work or waits already, is being
  // indexed, or tiles of another one are being made (during stills of another one it can: its tiles go first)
  prevResume.hidden = !(source?.connected && source.index && p.missing?.source === source.id && p.missing.count > 0);
  showRun(p);
  // "Abbrechen" and "Vorschauen fortsetzen" take turns: so does the focus
  if (active === prevCancel && prevLine.hidden && !prevResume.hidden) prevResume.focus({ preventScroll: true });
  if (active === prevResume && prevResume.hidden && !prevLine.hidden) prevCancel.focus({ preventScroll: true });
}

const PAUSED_FOR = { transfer: "mStillsPausedTransfer", playing: "mStillsPausedPlaying" }; // a request is over too soon
const PAUSED_SHORT = { transfer: "mStillsPausedRun", playing: "mStillsPausedVideo" }; // the same in one line

/** "12 von 60", for a source whose videos get stills as well "Kacheln 60/60 · Standbilder 2/9". */
function previewCounts(run) {
  return t(run.stills_total ? "mPreviewsBoth" : "mPreviewsCount", {
    done: formatNumber(run.done), total: formatNumber(run.total),
    stills: formatNumber(run.stills_done - run.stills_errors), stillsTotal: formatNumber(run.stills_total),
  });
}

function showRun(p) {
  const s = shell.status;
  const run = p.run;
  const name = (id) => sourceById(id)?.name ?? id;
  if (run && running(run)) {
    s.prevLine.hidden = false;
    const all = t("mPreviewsRunning", { name: name(run.source), counts: previewCounts(run) });
    setLine(s.prevText, run.source === state.sourceId ? t("mPreviewsOwn") : t("mPreviewsFor", { name: name(run.source) }), all);
    setLine(s.prevCounts, previewCounts(run), all);
    const [done, total] = run.stage === "stills" ? [run.stills_done, run.stills_total] : [run.done, run.total];
    s.prevBar.fill.style.width = `${total ? (done * 100) / total : 0}%`;
    const queued = p.pending.length ? t("mPreviewsQueued", { count: p.pending.length }, { count: p.pending.length }) : null;
    const note = (texts) => [Object.hasOwn(texts, run.waiting ?? "") ? t(texts[run.waiting]) : null, queued].filter(Boolean).join(" ");
    setNote(s.prevNote, note(PAUSED_SHORT), { full: note(PAUSED_FOR), minor: true });
    return;
  }
  s.prevLine.hidden = true;
  let note = "";
  let short = null;
  let minor = false;
  // also a run that stopped early while this page was not open
  if (run && (shell.runNote || (run.source === state.sourceId && run.state !== "done"))) {
    if (run.state === "done") {
      const key = run.stills_errors > 0 ? "mPreviewsIncomplete" : "mPreviewsDone";
      note = t(key, { name: name(run.source), counts: previewCounts(run), count: formatNumber(run.stills_errors) }, { count: run.stills_errors });
      if (run.no_preview > 0) note += ` ${t("mPreviewsNone", { count: formatNumber(run.no_preview) })}`;
      if (run.stills_none > 0) note += ` ${t("mStillsNone", { count: formatNumber(run.stills_none) })}`;
      minor = key === "mPreviewsDone";
    }
    if (run.state === "cancelled") {
      note = t("mPreviewsCancelled", { name: name(run.source), counts: previewCounts(run) });
      if (run.source === state.sourceId) short = t("mPreviewsStopped", { counts: previewCounts(run) });
    }
    if (run.state === "error") {
      const message = runError(run.error).replace(/[^.!?]$/, "$&."); // another sentence follows
      note = t("mPreviewsFailed", { name: name(run.source), counts: previewCounts(run), message });
    }
  }
  setNote(s.prevNote, short ?? note, { full: note, minor });
}

function updateNotes(p) {
  shell.ffmpegNote.hidden = p.ffmpeg !== false;
  shell.cacheText.textContent = t("mCache", { size: formatSize(p.cache?.bytes ?? 0), files: formatNumber(p.cache?.files ?? 0) }, { files: p.cache?.files ?? 0 });
}

async function clearCache() {
  if (!(await confirmDialog(t("mCacheConfirm"), t("mCacheClear")))) return;
  try {
    const r = await api("DELETE", "/api/media/cache");
    shell.cacheText.textContent = t("mCache", { size: formatSize(r.cache.bytes), files: formatNumber(r.cache.files) }, { files: r.cache.files });
    turns.ready.clear();
    state.dist.data = null; // says which previews are there
    showToast(t("mCacheCleared"));
    kickPoll();
  } catch (err) {
    showToast(errorText(err), true);
  }
}

function kickPoll() {
  if (!shell) return;
  clearTimeout(shell.pollTimer);
  poll();
}

async function poll() {
  const me = shell;
  if (!me?.root.isConnected) return;
  clearTimeout(me.pollTimer);
  const seq = ++me.pollSeq;
  const ofSource = state.sourceId ? `?${query({ source: state.sourceId })}` : "";
  let idx;
  let prev;
  try {
    [idx, prev] = await Promise.all([api("GET", "/api/media/index"), api("GET", `/api/media/previews${ofSource}`)]);
  } catch {
    if (seq === me.pollSeq) me.pollTimer = setTimeout(poll, POLL_IDLE_MS);
    return;
  }
  if (me !== shell || !me.root.isConnected || seq !== me.pollSeq) return; // a later poll is on its way

  // index build
  const b = idx.build;
  state.build = b;
  if (running(b)) {
    me.buildBusy = true;
  } else if (b && me.buildBusy) {
    me.buildBusy = false;
    state.lastBuild = b;
    for (const key of [...state.children.keys()]) if (key.startsWith(`${b.source}\u0000`)) state.children.delete(key);
    await loadSources(true);
    basket.load(); // are its files still in the index?
    if (b.source === state.sourceId && b.state === "done") loadFolder({ keep: true });
  }
  updateIndexBox();

  // previews
  const oldRun = state.previews?.run;
  const ffmpegNow = prev.ffmpeg && !state.previews?.ffmpeg; // found since the last poll (or this is the first)
  state.previews = prev;
  if (ffmpegNow) ffmpegFound();
  const run = prev.run;
  const tiling = running(run) && run.stage !== "stills"; // the stills that follow can take hours
  if (running(run)) {
    me.runBusy = true;
    me.runNote = false;
  } else if (run && me.runBusy) {
    me.runBusy = false;
    me.runNote = true;
  }
  if (tiling) {
    me.tilesBusy = true;
    if (run.source === state.sourceId && oldRun?.done !== run.done && performance.now() - me.retriedAt > RETRY_GIVEN_UP_MS) retryFailed();
  } else if (run && me.tilesBusy) {
    me.tilesBusy = false;
    if (run.source === state.sourceId) {
      retryFailed();
      refreshFolderInPlace();
    }
  }
  if (run && !tiling && run.started_at !== me.coversAfter) { // also a run too short to be seen running
    me.coversAfter = run.started_at;
    if (run.source === state.sourceId) retryCovers();
  }
  updatePreviewBox(prev);
  updateNotes(prev);

  const stills = running(run) && !tiling;
  const busy = running(b) || tiling || running(prev.job) || (prev.pending.length > 0 && !stills);
  const pause = busy || stills ? POLL_BUSY_MS : POLL_IDLE_MS;
  me.polls = busy ? 0 : me.polls + 1;
  if (!busy && me.polls % ((SOURCES_EVERY * POLL_IDLE_MS) / pause) === 0) { // also during hours of stills
    loadSources();
    me.watching?.retry();
  }
  me.pollTimer = setTimeout(poll, pause);
}

// ------------------------------------------------------------------ folder tree
function childKey(source, path) {
  return `${source}\u0000${path}`;
}

/** The tree keeps folders by name, as the server sorts them (casefold; upper, then lower case comes closest), also when the gallery shows them by size. A copy: the gallery keeps its order. */
function foldersByName(folders) {
  const key = (f) => f.name.toUpperCase().toLowerCase();
  return [...folders].sort((a, b) => (key(a) < key(b) ? -1 : key(a) > key(b) ? 1 : 0));
}

function expandedSet(source) {
  if (!state.expanded.has(source)) state.expanded.set(source, new Set([""]));
  return state.expanded.get(source);
}

async function ensureChildren(source, paths) {
  const missing = paths.filter((p) => !state.children.has(childKey(source, p)));
  await Promise.all(missing.map(async (p) => {
    try {
      const data = await api("GET", `/api/media/folder?${query({ source, path: p, sort: "auto" })}`);
      state.children.set(childKey(source, p), data.folders);
    } catch {
      /* the tree simply stays closed there */
    }
  }));
}

async function toggleTree(source, path) {
  const open = expandedSet(source);
  if (open.has(path)) open.delete(path);
  else {
    open.add(path);
    await ensureChildren(source, [path]);
  }
  if (source === state.sourceId) renderTree();
}

function renderTree() {
  const source = sourceById(state.sourceId);
  keepFocus(shell.tree, () => {
    if (!state.sourceId || !state.children.has(childKey(state.sourceId, ""))) {
      shell.tree.replaceChildren();
      return;
    }
    const open = expandedSet(state.sourceId);
    const node = (name, path, hasChildren, count) => {
      const isOpen = open.has(path);
      const current = path === state.path;
      const toggle = hasChildren
        ? el("button", {
          class: "m-tree-toggle", type: "button", "aria-expanded": String(isOpen), "data-focus": `tt-${path}`,
          "aria-label": t(isOpen ? "mTreeCollapse" : "mTreeExpand", { name }),
          onclick: () => toggleTree(state.sourceId, path),
        }, icon("chevron"))
        : el("span", { class: "m-tree-spacer", "aria-hidden": "true" });
      const link = el(
        "a",
        { class: `m-tree-link${current ? " active" : ""}`, href: mediaHref(state.sourceId, path), "aria-current": current ? "page" : null, "data-focus": `tl-${path}` },
        el("span", { class: "m-tree-name" }, name),
        count != null ? el("span", { class: "m-tree-count" }, formatNumber(count)) : null,
      );
      const kids = isOpen ? state.children.get(childKey(state.sourceId, path)) : null;
      return el(
        "li",
        {},
        el("div", { class: "m-tree-row" }, toggle, link),
        kids?.length ? el("ul", {}, kids.map((f) => node(f.name, f.path, f.total_media > f.media, f.total_media))) : null,
      );
    };
    const rootKids = state.children.get(childKey(state.sourceId, ""));
    const root = node(source?.name ?? state.sourceId, "", rootKids.length > 0, null);
    shell.tree.replaceChildren(root);
  });
}

// ------------------------------------------------------------------ gallery
function syncTitle() {
  const name = state.path ? state.path.split("/").pop() : sourceById(state.sourceId)?.name ?? "";
  shell.title.textContent = name;
  const parent = state.path.split("/").slice(0, -1);
  const focused = shell.upBox.contains(document.activeElement);
  fill(shell.upBox, state.path ? upLink(mediaHref(state.sourceId, parent.join("/")), parent.at(-1) ?? sourceName()) : null);
  if (focused) (shell.upBox.firstChild ?? shell.title).focus({ preventScroll: true });
  document.title = `${name ? `${name} – ` : ""}${t("media")} – SizeSeekerWeb`;
}

/** "↑ Übergeordneter Ordner" above the gallery and above the content of a target folder. */
function upLink(href, name) {
  return el("a", { class: "btn small", href, title: name, "data-focus": "up" }, icon("up"), t("mParentFolder"), el("span", { class: "sr-only" }, `: ${name}`));
}

function openFolder(sourceId, path) {
  const changedSource = sourceId !== state.sourceId;
  const sameFolder = sourceId === state.sourceId && path === state.path && state.folder?.source === sourceId && state.folder?.path === path;
  state.sourceId = sourceId;
  state.path = path;
  setLast({ source: sourceId, path });
  if (state.selected && (state.selected.entry.source !== sourceId || state.selected.folderPath !== path)) leaveDetails();
  renderSources();
  renderCrumbs();
  updateIndexBox();
  syncOffline();
  syncTitle();
  if (changedSource) {
    if (state.previews) updatePreviewBox(state.previews);
    kickPoll(); // are previews of this source missing?
    shell.sourcesAside.scrollTop = 0;
    shell.tree.replaceChildren(); // of the source before
  }
  if (!sameFolder || !shell.tiles.size) loadFolder();
  else renderTree();
}

function syncOffline() {
  const source = sourceById(state.sourceId);
  shell.offline.hidden = !source || source.connected || !source.index;
  shell.offline.textContent = t(source?.allowed === false ? "mNotAllowedLong" : "mOfflineNote");
}

async function loadFolder({ keep = false } = {}) {
  const seq = ++folderSeq;
  const { sourceId, path, sort } = state;
  if (!keep) {
    if (shell.galleryBody.contains(document.activeElement)) shell.title.focus({ preventScroll: true }); // a folder was opened there
    shell.addAll.disabled = true;
    shell.meta.textContent = "";
    shell.chip.hidden = true;
    shell.galleryBody.replaceChildren(el("p", { class: "loading" }, t("loading")));
    shell.tiles.clear();
    shell.failed.clear();
  }
  let data;
  try {
    data = await api("GET", `/api/media/folder?${query({ source: sourceId, path, sort })}`);
    await shell.sourcesReady; // tiles need the name and the connection state of their source
  } catch (err) {
    await shell.sourcesReady;
    if (seq !== folderSeq) return;
    state.folder = null;
    shell.addAll.disabled = true;
    shell.tiles.clear();
    shell.failed.clear();
    shell.chip.hidden = true;
    shell.meta.textContent = "";
    const source = sourceById(sourceId);
    const actions = [];
    let text = errorText(err);
    if (source?.allowed === false) {
      text = t("mNotAllowedLong");
    } else if (err.code === "not_indexed") {
      if (source?.connected) actions.push(el("button", { class: "btn primary", type: "button", onclick: startIndex }, icon("refresh"), t("mIndexStart")));
      else text += ` ${t("mDisconnected")}.`;
    } else if (err.status === 404 && path) {
      text = t("mFolderMissing");
      actions.push(el("a", { class: "btn", href: mediaHref(sourceId) }, t("mToRoot")));
    } else if (err.status === 404) {
      text = t("mUnknownSource");
      if (state.last?.source === sourceId) setLast(null);
    }
    shell.galleryBody.replaceChildren(el("div", { class: "panel message" }, el("p", {}, text), actions.length ? el("div", { class: "actions" }, actions) : null));
    shell.tree.replaceChildren();
    return;
  }
  if (seq !== folderSeq) return;
  state.folder = data;
  state.children.set(childKey(sourceId, path), foldersByName(data.folders));
  // open the way to this folder in the tree
  const open = expandedSet(sourceId);
  const parts = path ? path.split("/") : [];
  const ancestors = [""].concat(parts.map((_, i) => parts.slice(0, i + 1).join("/")));
  ancestors.forEach((p) => open.add(p));
  renderGallery(data);
  ensureChildren(sourceId, ancestors).then(() => {
    if (seq === folderSeq && shell) renderTree();
  });
  renderTree();
}

function renderGallery(data) {
  const source = sourceById(data.source);
  shell.meta.textContent = [
    t("mFolderStats", { files: formatNumber(data.media), size: formatSize(data.bytes) }, { files: data.media }),
    data.total_media > data.media ? t("mFolderTotal", { files: formatNumber(data.total_media), size: formatSize(data.total_bytes) }, { files: data.total_media }) : null,
    t("mIndexedAt", { time: formatTime(data.index.created_at) }),
  ].filter(Boolean).join(" · ");
  shell.addAll.disabled = !data.files.some((f) => f.kind === "video");

  // scheme chip / warning
  const schemeName = { gopro: "GoPro", samsung: "Samsung", iphone: "iPhone" }[data.scheme];
  let chipText = "";
  let warn = false;
  if (data.files.length) {
    if (data.sort === "auto") {
      chipText = t({ gopro: "mSchemeGopro", samsung: "mSchemeSamsung", iphone: "mSchemeIphone" }[data.scheme] ?? "mSchemeNone");
    } else if (data.chapters_split) {
      chipText = t("mChaptersSplit");
      warn = true;
    } else if (schemeName) {
      chipText = t("mSchemeManual", { scheme: schemeName });
    }
  }
  shell.chip.textContent = chipText;
  shell.chip.className = warn ? "m-chip warn" : "m-chip";
  shell.chip.setAttribute("role", warn ? "alert" : "note");
  shell.chip.hidden = !chipText;

  shell.tiles.clear();
  shell.failed.clear();
  shell.noCover.clear();
  shell.heads.clear();
  if (!data.files.length && !data.folders.length) {
    shell.galleryBody.replaceChildren(el("p", { class: "empty" }, t("mNoMedia")));
    return;
  }
  const ctx = { data, source, offline: !source?.connected };
  keepFocus(shell.galleryBody, () => shell.galleryBody.replaceChildren(state.mode === "grid" ? gridView(ctx) : listView(ctx)));
  syncSelected();
  syncDateHint();
}

// -- folders among the files
function mediaCount(count) {
  return t(count === 1 ? "mMediaCountOne" : "mMediaCount", { count: formatNumber(count) });
}

/**
 * A folder as a tile, in the gallery and in target folders alike. ``setPicture(src, options)``
 * shows a picture from the folder (options as for ``picture``), ``setFacts(...)`` what is in it.
 */
function folderTile({ href, name, focus, badge = null }) {
  const thumbBox = el("span", { class: "m-thumb" });
  const facts = el("span", { class: "m-tile-row m-tile-facts" });
  const li = el(
    "li",
    { class: "m-tile m-folder" },
    el(
      "a",
      { class: "m-folder-link", href, draggable: "false", "data-focus": focus },
      thumbBox,
      el("span", { class: "m-tile-body" },
        el("span", { class: "m-name", title: name }, el("span", { class: "sr-only" }, `${t("mTypeFolder")}: `), name),
        facts),
    ),
  );
  const setPicture = (src, options) => fill(thumbBox, picture(src, "dir", options).box, el("span", { class: "m-folder-mark" }, icon("dir")), badge);
  const setFacts = (...nodes) => fill(facts, nodes);
  return { li, setPicture, setFacts };
}

/** How many pictures and videos are in a folder, as a label on its tile. */
function folderCount(count) {
  return el("span", { class: "m-size m-folder-count" }, mediaCount(count));
}

/** For ``picture``: a folder without a picture so far gets another chance after the next previews (retryCovers). */
function coverOptions(url) {
  return { onfail: (img) => shell.noCover.set(img, url), onload: (img) => shell.noCover.delete(img) };
}

function coverUrl(source, path) {
  return `/api/media/cover?${query({ source, path })}`;
}

function sourceFolderTile(data, folder) {
  const tile = folderTile({ href: mediaHref(data.source, folder.path), name: folder.name, focus: `dir-${folder.path}` });
  const url = coverUrl(data.source, folder.path);
  tile.setPicture(url, coverOptions(url));
  tile.setFacts(folderCount(folder.total_media), el("span", { class: "m-size" }, formatSize(folder.total_bytes)));
  return tile.li;
}

function folderRow(data, folder) {
  const href = mediaHref(data.source, folder.path);
  const url = coverUrl(data.source, folder.path);
  return el(
    "tr",
    { class: "m-folder" },
    el("td", { class: "m-cell-thumb" }, el("a", { class: "m-thumb small", href, tabindex: "-1", "aria-hidden": "true" },
      picture(url, "dir", coverOptions(url)).box, el("span", { class: "m-folder-mark" }, icon("dir")))),
    el("td", { class: "m-cell-name" }, el("a", { class: "m-name-btn", href, title: folder.name, "data-focus": `dir-${folder.path}` },
      el("span", { class: "sr-only" }, `${t("mTypeFolder")}: `), folder.name)),
    el("td", { class: "m-cell-count" }, mediaCount(folder.total_media)),
    el("td", { class: "num" }, formatSize(folder.total_bytes)),
    el("td", {}, dateCell({ mtime: null })),
    el("td", {}),
  );
}

/** New previews were made: maybe also of files in folders that had no picture. */
function retryCovers() {
  const waiting = [...shell.noCover];
  shell.noCover.clear();
  for (const [img, url] of waiting) if (img.isConnected) img.src = `${url}&r=${++retryCounter}`;
}

function fileRef(ctx, file) {
  const path = relPath(ctx.data.path, file.name);
  return {
    key: basketKey(ctx.data.source, path),
    entry: { source: ctx.data.source, path, name: file.name, size: file.size, kind: file.kind, sourceName: ctx.source?.name ?? ctx.data.source },
    file,
    folderPath: ctx.data.path,
  };
}

/**
 * Picture of a tile/row/basket entry; falls back to a symbol when there is none.
 * A picture that failed only for now is loaded again on its own (see retryLater);
 * ``ongiveup`` is called when that did not help, ``again()`` allows one more try.
 */
function thumb(source, path, kind, { offline = false, cached = true, onload, ongiveup, turn } = {}) {
  const job = { img: null, url: thumbUrl(source, path), tries: 0, due: 0, ongiveup };
  const pic = picture(offline && !cached ? null : job.url, kind, {
    onfail: () => retryLater(job),
    onload: () => {
      job.tries = 0;
      retryJobs.delete(job);
      onload?.();
    },
    turn,
  });
  job.img = pic.img;
  const again = () => {
    if (!job.img) return;
    job.tries = RETRY_DELAYS.length - 1;
    job.due = 0;
    retryJobs.add(job);
    scheduleRetries();
  };
  job.again = again; // also once ffmpeg is found (see ffmpegFound)
  return { ...pic, again };
}

// Pictures waiting for a new try. One at a time: side by side they would only block each other at the phone again.
const retryJobs = new Set();
let retryTimer = null;
let retryActive = false;
const ffmpegJobs = new Set(); // pictures that need ffmpeg, which was not found: they wait for it, see ffmpegFound

function retryLater(job) {
  if (!job.img.isConnected) return; // no longer shown
  if (job.tries >= RETRY_DELAYS.length) {
    job.ongiveup?.();
    return;
  }
  job.due = performance.now() + RETRY_DELAYS[job.tries];
  retryJobs.add(job);
  scheduleRetries();
}

function scheduleRetries(delay = RETRY_TICK_MS) {
  if (retryActive || retryTimer || !retryJobs.size) return;
  retryTimer = setTimeout(runRetry, delay);
}

/** The next picture that is due, those on screen first; pictures in a hidden step wait. */
function nextRetry() {
  if (running(state.previews?.job)) return null; // a transfer holds the phone: do not waste tries
  const now = performance.now();
  let other = null;
  for (const job of retryJobs) {
    if (job.due > now || !job.img.getClientRects().length) continue;
    const { top, bottom } = job.img.getBoundingClientRect();
    if (bottom > 0 && top < innerHeight) return job;
    other ??= job;
  }
  return other;
}

async function runRetry() {
  retryTimer = null;
  for (const job of retryJobs) if (!job.img.isConnected) retryJobs.delete(job);
  for (const job of ffmpegJobs) if (!job.img.isConnected) ffmpegJobs.delete(job);
  const job = nextRetry();
  if (job) {
    retryActive = true;
    retryJobs.delete(job);
    job.tries += 1;
    const url = `${job.url}&r=${++retryCounter}`;
    try {
      await api("GET", url); // an <img> does not tell why it failed
      if (job.img.isConnected) job.img.src = url;
    } catch (err) {
      if (TEMPORARY_ERRORS.includes(err.code)) retryLater(job);
      else if (err.code === "not_cached" && job.img.isConnected) job.ongiveup?.(); // source unplugged
      else if (err.code === "ffmpeg_missing" && job.img.isConnected) ffmpegJobs.add(job); // the symbol remains until then
      // anything else stays as it is (no_preview, ...): the symbol remains
    }
    retryActive = false;
  }
  scheduleRetries(job ? 0 : RETRY_TICK_MS);
}

/** The server found ffmpeg after all (it looks again when it was found but did not run): one more try for what needed it. */
function ffmpegFound() {
  for (const job of ffmpegJobs) if (job.img.isConnected) job.again();
  ffmpegJobs.clear();
  const stills = stillsWithoutFfmpeg;
  stillsWithoutFfmpeg = null;
  if (stills?.seq === detailsSeq) stills.again();
}

/** ``turn``: the picture may have to be made first and waits for its turn (see loadInTurn); names its content. */
function picture(src, kind, { onfail, onload, turn } = {}) {
  const box = el("span", { class: "m-thumb-box" }, kind === "dir" ? icon("dir", "icon m-thumb-icon kind-dir") : icon(kind === "video" ? "video" : "image", "icon m-thumb-icon"));
  if (!src) return { box, img: null };
  const img = el("img", { src: turn ? null : src, alt: "", loading: "lazy", decoding: "async" });
  img.addEventListener("error", () => {
    img.classList.remove("loaded");
    img.classList.add("failed"); // not hidden: a lazy picture without a box would never load again
    onfail?.(img);
  });
  img.addEventListener("load", () => {
    img.classList.remove("failed");
    img.classList.add("loaded");
    onload?.(img);
  });
  box.append(img);
  if (turn) loadInTurn(img, src, turn);
  return { box, img };
}

// Step 2 shows files whose previews are made while the browser waits for them. Only a few at a time, so that
// they never hold all connections; what is under way keeps its place until the server is done, also when its
// folder is left or drawn again, and is not asked for twice.
const turns = {
  waiting: new Map(), // <img> -> { src, key, near }
  busy: new Set(), // keys under way
  ready: new Set(), // keys that were loaded: no need to wait again
};
const nearScreen = new IntersectionObserver((changes) => {
  for (const { target, isIntersecting } of changes) {
    const turn = turns.waiting.get(target);
    if (turn) turn.near = isIntersecting;
  }
  nextTurns();
}, { rootMargin: "400px 0px" });

function loadInTurn(img, src, key) {
  if (turns.ready.has(key)) {
    img.src = src;
    return;
  }
  turns.waiting.set(img, { src, key, near: false });
  nearScreen.observe(img);
}

function endTurn(img) {
  turns.waiting.delete(img);
  nearScreen.unobserve(img);
}

function nextTurns() {
  for (const [img, { src, key, near }] of turns.waiting) {
    if (!img.isConnected) {
      endTurn(img); // another folder, or drawn again
    } else if (turns.ready.has(key)) {
      endTurn(img);
      img.src = src;
    } else if (near && turns.busy.size < TILES_AT_ONCE && !turns.busy.has(key)) {
      turns.busy.add(key);
      const loader = new Image(); // not the shown one, which may be replaced meanwhile
      loader.onload = () => {
        turns.busy.delete(key);
        turns.ready.add(key);
        nextTurns();
      };
      loader.onerror = () => {
        turns.busy.delete(key);
        for (const [other, turn] of [...turns.waiting]) {
          if (turn.key !== key) continue;
          endTurn(other);
          if (other.isConnected) other.dispatchEvent(new Event("error")); // as if it had tried itself
        }
        nextTurns();
      };
      loader.src = src;
    }
  }
}

function addButton(ref, extraClass = "") {
  const button = el("button", { class: `btn m-add ${extraClass}`, type: "button" });
  button.addEventListener("click", () => {
    if (basket.has(ref.entry.source, ref.entry.path)) basket.remove(ref.entry.source, ref.entry.path);
    else basket.add(ref.entry);
  });
  syncAddButton(button, ref);
  return button;
}

function syncAddButton(button, ref) {
  const inside = basket.has(ref.entry.source, ref.entry.path);
  button.classList.toggle("in", inside);
  button.replaceChildren(t(inside ? "mInBasket" : "mAddShort"), el("span", { class: "sr-only" }, ` – ${ref.entry.name}`));
}

/** "3 Teile · 26:40 · 11,2 GB"; the duration only once it is known for every part. */
function groupInfo(data, group) {
  const members = data.files.filter((f) => f.group === group.key);
  const total = members.reduce((sum, f) => sum + (f.duration ?? NaN), 0);
  return [
    t("mParts", { count: group.parts }, { count: group.parts }),
    Number.isNaN(total) ? null : clock(total),
    formatSize(group.size),
  ].filter(Boolean).join(" · ");
}

function gridView(ctx) {
  const { data } = ctx;
  const groups = new Map(data.groups.map((g) => [g.key, g]));
  const heads = data.sort === "auto" && data.order === "gopro";
  const sections = [];
  for (const file of data.files) {
    const key = heads && file.parts > 1 ? file.group : null; // all others in a row share one grid
    let section = sections[sections.length - 1];
    if (!section || section.key !== key) {
      section = { key, files: [] };
      sections.push(section);
    }
    section.files.push(file);
  }
  const folders = data.folders.map((folder) => sourceFolderTile(data, folder));
  if (folders.length && (!sections.length || sections[0].key)) sections.unshift({ key: null, files: [] }); // not below the heading of a recording
  return el("div", { class: "m-sections" }, sections.map((section, i) => {
    const group = section.key ? groups.get(section.key) : null;
    let head = null;
    if (group) {
      const info = el("small", {}, groupInfo(data, group));
      shell.heads.set(section.key, info);
      head = el("h2", { class: "m-group-head" }, t("mRecording", { n: String(group.recording).padStart(4, "0") }), info);
    }
    return el("section", { class: head ? "m-section" : "m-section m-no-head" }, head, el("ul", { class: "m-grid" }, i ? null : folders, section.files.map((file) => tile(ctx, file))));
  }));
}

function tile(ctx, file) {
  const ref = fileRef(ctx, file);
  const pic = thumb(ctx.data.source, ref.entry.path, file.kind, { offline: ctx.offline, cached: file.thumb, ongiveup: () => shell.failed.set(ref.key, ref), onload: () => pictureLoaded(ref) });
  ref.again = pic.again;
  ref.dur = el("span", { class: "m-dur", hidden: file.kind !== "video" || file.duration == null }, clock(file.duration));
  ref.check = el("span", { class: "m-check", hidden: true }, icon("check"));
  ref.open = el(
    "button",
    { class: "m-thumb", type: "button", "aria-label": t("mOpenDetails", { name: file.name }), "data-focus": `open-${ref.key}` },
    pic.box,
    ref.dur,
    ref.check,
  );
  ref.open.addEventListener("click", () => openDetails(ref, ref.open));
  ref.add = addButton(ref, "small");
  const group = recordingText(file);
  ref.li = el(
    "li",
    { class: "m-tile" },
    ref.open,
    el(
      "div",
      { class: "m-tile-body" },
      el("span", { class: "m-name", title: file.name }, file.name),
      group ? el("span", { class: "m-group" }, group) : null,
      el("div", { class: "m-tile-row" }, el("span", { class: "m-size" }, formatSize(file.size)), ref.add),
    ),
  );
  syncTile(ref);
  shell.tiles.set(ref.key, ref);
  return ref.li;
}

/** Why a date is marked; ``data``: the listing the file is shown in. */
function dateHint(data) {
  const byName = data?.sort === "auto" && data.scheme;
  return byName ? `${t("mDateUnreliableHint")} ${t("mOrderFromName")}` : t("mDateUnreliableHint");
}

function dateCell(file, data) {
  if (file.mtime == null) return el("span", { class: "m-date" }, "–");
  const text = formatTime(file.mtime);
  if (!file.date_unreliable) return el("span", { class: "m-date" }, text);
  return el(
    "span",
    { class: "m-date unreliable", title: dateHint(data) },
    `⚠ ${text}`,
    el("small", {}, ` (${t("mDateUnreliable")})`),
  );
}

function listView(ctx) {
  const rows = ctx.data.files.map((file) => {
    const ref = fileRef(ctx, file);
    const pic = thumb(ctx.data.source, ref.entry.path, file.kind, { offline: ctx.offline, cached: file.thumb, ongiveup: () => shell.failed.set(ref.key, ref), onload: () => pictureLoaded(ref) });
    ref.again = pic.again;
    ref.dur = el("span", { class: "m-dur", hidden: file.kind !== "video" || file.duration == null }, clock(file.duration));
    ref.check = el("span", { class: "m-check", hidden: true }, icon("check"));
    ref.open = el("button", { class: "m-thumb small", type: "button", "aria-label": t("mOpenDetails", { name: file.name }), "data-focus": `open-${ref.key}` }, pic.box, ref.check);
    ref.open.addEventListener("click", () => openDetails(ref, ref.open));
    const nameButton = el("button", { class: "m-name-btn", type: "button", title: file.name }, file.name);
    nameButton.addEventListener("click", () => openDetails(ref, nameButton));
    ref.add = addButton(ref, "small");
    ref.li = el(
      "tr",
      {},
      el("td", { class: "m-cell-thumb" }, ref.open),
      el("td", { class: "m-cell-name" }, nameButton, file.kind === "video" ? el("small", { class: "m-list-dur" }, ref.dur) : null),
      el("td", { class: "m-cell-group" }, recordingText(file).split(" · ").map((part) => el("span", {}, part))),
      el("td", { class: "num" }, formatSize(file.size)),
      el("td", {}, dateCell(file, ctx.data)),
      el("td", { class: "m-cell-add" }, ref.add),
    );
    syncTile(ref);
    shell.tiles.set(ref.key, ref);
    return ref.li;
  });
  return el(
    "div",
    { class: "m-table-wrap" },
    el(
      "table",
      { class: "m-table" },
      el("thead", {}, el("tr", {},
        el("th", { scope: "col" }, el("span", { class: "sr-only" }, t("mColPreview"))),
        el("th", { scope: "col" }, t("name")),
        el("th", { scope: "col" }, t("mColGroup")),
        el("th", { scope: "col", class: "num" }, t("size")),
        el("th", { scope: "col" }, t("mColDate")),
        el("th", { scope: "col" }, el("span", { class: "sr-only" }, t("mBasket"))))),
      el("tbody", {}, ctx.data.folders.map((folder) => folderRow(ctx.data, folder)), rows),
    ),
  );
}

function syncTile(ref) {
  const inside = basket.has(ref.entry.source, ref.entry.path);
  ref.li.classList.toggle("in-basket", inside);
  ref.check.hidden = !inside;
  syncAddButton(ref.add, ref);
}

function syncSelected() {
  const key = state.selected ? basketKey(state.selected.entry.source, state.selected.entry.path) : null;
  for (const [k, ref] of shell.tiles) ref.li.classList.toggle("selected", k === key);
}

/** One more try for given up tiles; files without a preview are not among them. */
function retryFailed() {
  shell.retriedAt = performance.now();
  const refs = [...shell.failed.values()];
  shell.failed.clear();
  for (const ref of refs) ref.again();
  retryCovers();
}

/** Durations are found while a preview is made: fetch them once a burst of pictures has loaded. */
function pictureLoaded(ref) {
  if (ref.file.kind !== "video" || ref.file.duration != null || shell.durationTimer) return;
  shell.durationTimer = setTimeout(() => {
    if (!shell) return;
    shell.durationTimer = null;
    refreshFolderInPlace();
  }, 1500);
}

/** New durations into the shown tiles, without rebuilding them. */
async function refreshFolderInPlace() {
  const { sourceId, path, sort } = state;
  if (!sourceId) return;
  let data;
  try {
    data = await api("GET", `/api/media/folder?${query({ source: sourceId, path, sort })}`);
  } catch {
    return;
  }
  if (!shell || sourceId !== state.sourceId || path !== state.path) return;
  for (const file of data.files) {
    const ref = shell.tiles.get(basketKey(sourceId, relPath(path, file.name)));
    if (!ref) continue;
    ref.file.duration = file.duration;
    ref.file.thumb = file.thumb;
    if (file.kind === "video" && file.duration != null) {
      ref.dur.textContent = clock(file.duration);
      ref.dur.hidden = false;
    }
  }
  for (const group of data.groups) {
    const info = shell.heads.get(group.key);
    if (info) info.textContent = groupInfo(data, group);
  }
}

function setMode(mode) {
  if (state.mode === mode) return;
  state.mode = mode;
  syncMode();
  if (state.folder && state.folder.source === state.sourceId && state.folder.path === state.path) renderGallery(state.folder);
}

function syncMode() {
  shell.gridButton.setAttribute("aria-pressed", String(state.mode === "grid"));
  shell.listButton.setAttribute("aria-pressed", String(state.mode === "list"));
}

function addAllVideos() {
  const data = state.folder;
  if (!data) return;
  const source = sourceById(data.source);
  const ctx = { data, source };
  const added = basket.add(data.files.filter((f) => f.kind === "video").map((f) => fileRef(ctx, f).entry));
  showToast(added ? t("mAddedVideos", { count: formatNumber(added) }, { count: added }) : t("mNoNewVideos"));
}

// ------------------------------------------------------------------ details
// What the details could not show for want of their source is asked for again once it is back (see loadSources).
// What failed for another reason stays as it is.
const SOURCE_AWAY = ["not_cached", "source_disconnected", "device_error"];
// A phone that was just plugged in can be gone again for a moment, or be there without its storage. What fails for
// that is asked for again after these pauses (ms), then no more until the source comes back the next time.
const BACK_DELAYS = [2000, 4000, 8000, 16000];
const NOT_YET = [...SOURCE_AWAY, ...TEMPORARY_ERRORS, "file_missing"]; // "file_missing": its storage is not there yet
let backTimer = null;
const untilBack = new Map(); // part of the details ("stills", "image") -> { seq, again }
let stillsWithoutFfmpeg = null; // { seq, again }: asked for again once ffmpeg is found (see ffmpegFound)

/** ``again`` runs once the source of the details ``seq`` is connected again, unless other details are shown by then. */
function whenBack(part, seq, again) {
  untilBack.set(part, { seq, again });
}

/** The source of the open details is connected again. What fails again waits for the next of BACK_DELAYS. */
function sourceBack(tries = 0) {
  clearTimeout(backTimer);
  const source = state.selected?.entry.source;
  if (!sourceById(source)?.connected) return; // gone again: the next time it comes back all of this starts anew
  if (tries < BACK_DELAYS.length) backTimer = setTimeout(sourceBack, BACK_DELAYS[tries], tries + 1);
  const parts = [...untilBack.values()];
  untilBack.clear();
  for (const { seq, again } of parts) if (seq === detailsSeq) again();
  shell.lightbox.again(); // its original, if that was missing for the same reason
}

function openDetails(ref, opener) {
  const before = state.selected;
  const same = before && basketKey(before.entry.source, before.entry.path) === ref.key;
  state.selected = { entry: ref.entry, file: ref.file, folderPath: ref.folderPath, wish: same ? before.wish : null };
  shell.detailsOpener = opener;
  shell.detailsKey = ref.key;
  setBasketOpen(false); // in small windows it would cover them
  renderDetails();
  syncSelected();
  shell.details.querySelector("h2")?.focus();
}

function emptyDetails() {
  state.selected = null;
  detailsSeq++; // late answers no longer count
  shell.watching = null;
  shell.details.hidden = true;
  shell.details.replaceChildren();
  syncSelected();
}

function closeDetails() {
  emptyDetails();
  const opener = shell.detailsOpener?.isConnected ? shell.detailsOpener : shell.tiles.get(shell.detailsKey)?.open;
  opener?.focus();
}

/** Another folder or source is opened: its files have nothing to do with the open details. */
function leaveDetails() {
  const { details, lightbox } = shell;
  closePlayer(); // gives the focus back to the details, as the enlarged view does
  if (lightbox.dialog.open) lightbox.dialog.close();
  const focused = details.contains(document.activeElement);
  emptyDetails();
  if (focused) view.focus({ preventScroll: true }); // the tile it was opened from is going away, too
}

function renderDetails() {
  const sel = state.selected;
  const seq = ++detailsSeq;
  const { entry, file } = sel;
  const source = sourceById(entry.source);
  const closeButton = el("button", { class: "btn icon-btn small", type: "button", "aria-label": t("mCloseDetails"), title: t("mCloseDetails"), onclick: closeDetails }, icon("close"));
  const media = el("div", { class: "m-details-media" });
  const rows = [
    [t("size"), formatSize(file.size)],
    file.kind === "video" ? [t("mInfoDuration"), el("span", { "data-info": "duration" }, file.duration != null ? clock(file.duration) : "–")] : null,
    [t("mColDate"), dateCell(file, state.folder)],
    file.taken ? [t("mInfoTaken"), formatTime(Date.parse(file.taken) / 1000)] : null,
    file.group ? [t("mColGroup"), recordingText(file)] : null,
    [t("mInfoPlace"), `${source?.name ?? entry.source} › ${sel.folderPath || "/"}`],
  ].filter(Boolean);
  const toggle = el("button", { class: "btn primary", type: "button" });
  const syncToggle = () => {
    const inside = basket.has(entry.source, entry.path);
    toggle.textContent = t(inside ? "mRemoveFromBasket" : "mAddToBasket");
    toggle.className = inside ? "btn" : "btn primary";
  };
  toggle.addEventListener("click", () => {
    if (basket.has(entry.source, entry.path)) basket.remove(entry.source, entry.path);
    else basket.add(entry);
  });
  syncToggle();
  shell.syncDetailsToggle = syncToggle;
  shell.watching = file.kind === "video"
    ? videoButtons(sel, { errorText, current: () => seq === detailsSeq, watch: () => watchJob(sel, media, seq) })
    : null;
  const actions = [toggle, ...(shell.watching?.nodes ?? [])];
  if (source?.type === "local" && source.connected && source.path) {
    const absolute = `${source.path.replace(/[\\/]+$/, "")}\\${entry.path.replaceAll("/", "\\")}`;
    actions.push(el("button", { class: "btn", type: "button", onclick: () => reveal(absolute) }, icon("reveal"), t("mRevealFolder")));
  } else if (source?.type === "mtp" && source.connected && source.reveal) {
    actions.push(el("button", { class: "btn", type: "button", onclick: () => revealOnPhone(entry) }, icon("reveal"), t("mRevealFolder")));
  }
  fill(
    shell.details,
    el("div", { class: "m-col-head" }, el("h2", { id: "m-details-title", tabindex: "-1", title: entry.name }, entry.name), closeButton),
    media,
    el("dl", { class: "m-info" }, rows.flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, v)])),
    file.date_unreliable ? el("p", { class: "warning m-note m-date-hint", role: "note" }, dateHint(state.folder)) : null,
    el("div", { class: "actions" }, actions),
    shell.watching?.note,
  );
  shell.details.hidden = false;
  if (file.kind === "video") loadFrames(sel, media, seq);
  else showImage(sel, media, seq);
}

const REVEAL_ERRORS = {
  phone_not_found: "mRevealNoPhone",
  phone_ambiguous: "mRevealAmbiguous",
  folder_not_found: "mRevealNoFolder",
  folder_ambiguous: "mRevealAmbiguous",
  busy: "mRevealBusy",
  timeout: "mRevealTimeout",
  unsupported: "mRevealUnsupported",
  failed: "mRevealFailed",
};

/** A file of a phone in Explorer: the server finds its folder by the index, the browser names only the file. */
async function revealOnPhone(entry) {
  try {
    const result = await api("POST", "/api/media/reveal", { source: entry.source, path: entry.path });
    showToast(t(result.selected ? "revealed" : "mRevealFolderOnly"));
  } catch (err) {
    showToast(REVEAL_ERRORS[err.code] ? t(REVEAL_ERRORS[err.code]) : errorText(err), true);
  }
}

/** The open details after the files were sorted in another way. */
function syncDateHint() {
  const note = shell.details.querySelector(".m-date-hint");
  if (!note) return;
  note.textContent = dateHint(state.folder);
  shell.details.querySelector(".m-date.unreliable").title = note.textContent;
}

function showImage(sel, box, seq) {
  const file = query({ source: sel.entry.source, path: sel.entry.path });
  const url = `/api/media/view?${file}`;
  const img = el("img", { src: url, alt: "" });
  const button = el("button", { class: "m-zoomable m-image", type: "button", "aria-label": t("mImageZoom") }, icon("image", "icon m-thumb-icon"), img);
  const note = el("p", { class: "m-status-note", hidden: true }, t("mNoImage"));
  img.addEventListener("error", () => {
    img.hidden = true;
    button.disabled = true;
    note.hidden = false;
    whenBack("image", seq, again);
  });
  /** Once the source is back. An <img> does not tell why it failed, so the server is asked first. */
  async function again() {
    const fresh = `${url}&r=${++retryCounter}`;
    try {
      await api("GET", fresh);
    } catch (err) {
      if (seq === detailsSeq && NOT_YET.includes(err.code)) whenBack("image", seq, again);
      return; // anything else stays as it is (no_preview, ...)
    }
    if (seq === detailsSeq) img.src = fresh;
  }
  img.addEventListener("load", () => {
    img.hidden = false;
    button.disabled = false;
    note.hidden = true;
  });
  button.addEventListener("click", () => openLightbox([{ src: url, label: sel.entry.name, original: `/api/media/full?${file}` }], 0, button));
  box.replaceChildren(button, note);
}

async function loadFrames(sel, box, seq) {
  const { source, path } = sel.entry;
  const late = () => seq !== detailsSeq || watchedSeq === seq; // other details, or the box shows a job by now
  box.replaceChildren(el("p", { class: "loading m-frames-loading" }, el("span", { class: "mini-spinner", "aria-hidden": "true" }), t("mFramesLoading")));
  let info;
  try {
    const { job } = await api("GET", "/api/media/frames/job");
    if (late()) return;
    if (sel.wish || (running(job) && job.source === source && job.path === path)) {
      watchJob(sel, box, seq);
      return;
    }
    info = await api("GET", `/api/media/frames?${query({ source, path })}`);
  } catch (err) {
    if (late()) return;
    const text = err.code === "no_preview" ? t("mNoFrames") : errorText(err);
    const retry = ["device_busy", "device_error", "cache_locked"].includes(err.code)
      ? el("button", { class: "btn small", type: "button", onclick: () => loadFrames(sel, box, seq) }, t("mRetry"))
      : null;
    const note = el("p", { class: "m-status-note" }, text);
    fill(box, note, retry);
    if (err.code === "ffmpeg_missing") stillsWithoutFfmpeg = { seq, again: () => note.isConnected && loadFrames(sel, box, seq) };
    if (SOURCE_AWAY.includes(err.code)) {
      whenBack("stills", seq, () => {
        if (!note.isConnected) return; // the box shows something else by now, e.g. a transfer
        const focused = box.contains(document.activeElement); // the button to try again goes
        loadFrames(sel, box, seq);
        if (focused) shell.details.querySelector("h2")?.focus({ preventScroll: true });
      });
    }
    return;
  }
  if (late()) return;
  if (info.duration != null) {
    sel.file.duration = info.duration;
    const row = shell.details.querySelector("[data-info=duration]");
    if (row) row.textContent = clock(info.duration);
  }
  if (info.available) {
    showFrames(sel, box, info);
    return;
  }
  if (info.needs_transfer) {
    const start = el(
      "button",
      { class: "btn primary", type: "button" },
      t("mFramesTransfer", { size: formatSize(info.size), time: formatDuration(info.estimated_seconds ?? 0) }),
    );
    start.addEventListener("click", async () => {
      start.disabled = true;
      try {
        await api("POST", "/api/media/frames", { source, path });
      } catch (err) {
        start.disabled = false;
        showToast(errorText(err), true);
        return;
      }
      watchJob(sel, box, seq);
    });
    box.replaceChildren(el("p", { class: "m-status-note" }, t("mFramesTransferHint")), start);
  }
}

const jobPause = () => new Promise((resolve) => setTimeout(resolve, 500));

async function watchJob(sel, box, seq) {
  if (watchedSeq === seq) return; // already shown
  watchedSeq = seq;
  const text = el("span", { class: "index-text" });
  const progress = bar();
  const cancel = el("button", { class: "btn small", type: "button", onclick: () => api("DELETE", "/api/media/frames/job").catch(() => {}) }, t("cancel"));
  box.replaceChildren(el("div", { class: "index-line m-job", "aria-live": "polite" }, el("span", { class: "mini-spinner", "aria-hidden": "true" }), text, progress.node, cancel));
  for (;;) {
    let job;
    try {
      job = (await api("GET", "/api/media/frames/job")).job;
    } catch {
      job = null;
    }
    if (seq !== detailsSeq) return;
    const step = jobStep(job, sel.entry, sel.wish);
    const wait = step.fulfil && document.querySelector("dialog[open]"); // the player does not cover a question
    if (!wait) shell.watching?.follow(job, step);
    if (step.show === "progress") {
      const percent = job.total ? (job.bytes * 100) / job.total : 0;
      text.textContent = job.state === "rendering"
        ? t("mFramesRendering")
        : t("mFramesTransferring", { done: formatSize(job.bytes), total: formatSize(job.total), percent: formatPercent(Math.floor(percent)) });
      progress.fill.style.width = `${percent}%`;
    }
    if (wait || !step.over) {
      await jobPause();
      continue;
    }
    watchedSeq = 0;
    if (step.show === "frames") {
      loadFrames(sel, box, seq);
      return;
    }
    const key = {
      cancelled: "mFramesCancelled", stopped: "mFramesStopped", video_failed: "mVideoFailed", frames_failed: "mFramesFailed",
    }[step.show];
    const locked = step.show === "video_failed" && job.error === "cache_locked"; // it was the copy, not a preview
    box.replaceChildren(
      el("p", { class: "m-status-note" }, t(key, { message: locked ? t("mVideoLocked") : runError(job.error) })),
      el("button", { class: "btn small", type: "button", onclick: () => loadFrames(sel, box, seq) }, t("mRetry")),
    );
    return;
  }
}

function showFrames(sel, box, info) {
  const duration = info.duration ?? sel.file.duration;
  const items = info.frames.map((src, i) => {
    const at = duration != null ? clock((duration * (i + 0.5)) / FRAME_COUNT) : "";
    return { src, label: at ? `${t("mFrameOf", { n: i + 1, count: FRAME_COUNT })} · ${at}` : t("mFrameOf", { n: i + 1, count: FRAME_COUNT }), at };
  });
  box.replaceChildren(el("ul", { class: "m-frames" }, items.map((item, i) => {
    const button = el(
      "button",
      { class: "m-zoomable", type: "button", "aria-label": t("mFrameZoom", { label: item.label }) },
      icon("video", "icon m-thumb-icon"),
      el("img", { src: item.src, alt: "", loading: "lazy" }),
      item.at ? el("span", { class: "m-dur" }, item.at) : null,
    );
    button.addEventListener("click", () => openLightbox(items, i, button));
    return el("li", {}, button);
  })));
}

// ------------------------------------------------------------------ enlarged view
const ORIGINAL_TEXTS = { loading: "mOriginalLoading", shown: "mOriginalShown", failed: "mOriginalMissing" };

/**
 * The picture of the enlarged view: zooms, can be moved and gets the original once it is zoomed (rules: zoom_rules.js).
 * ``note`` tells about the original. Nothing is left of a picture after the next ``show`` or ``clear``.
 */
function buildPicture() {
  const preview = el("img", { alt: "", draggable: "false" });
  const pic = el("div", { class: "m-lb-pic", hidden: true }, preview);
  const frame = el("div", { class: "m-lb-frame" }, pic);
  const note = el("p", { class: "m-lb-note", "aria-live": "polite" });
  let view = FITTED;
  let shown = null; // size of the shown file; null until the preview is there
  let ratio = 1;
  let base = null; // size of the fitted picture
  let url = null; // of the original
  let original = "none"; // see needsOriginal
  let missing = null; // why the original failed: the code of the server, if it said one
  let loading = null; // AbortController of the original
  let wish = null; // { point, part } a double click wants to zoom to once the original is there
  let aim = null; // of the mouse wheel, see keepsAim

  const geometry = () => {
    const box = frame.getBoundingClientRect();
    const room = { w: box.width, h: box.height };
    const size = fitted(room, ratio);
    const dpr = window.devicePixelRatio;
    return { frame: room, base: size, dpr, picture: shown, max: maxZoom(size, original === "shown" ? shown : null, dpr) };
  };
  const pointOf = (event) => {
    const box = frame.getBoundingClientRect();
    return { x: event.clientX - box.x - box.width / 2, y: event.clientY - box.y - box.height / 2 };
  };
  const apply = (next) => {
    view = next;
    pic.style.transform = view.zoom > 1 ? `translate(${view.x}px, ${view.y}px) scale(${view.zoom})` : "";
    frame.classList.toggle("zoomed", view.zoom > 1);
  };
  const refit = () => {
    const now = geometry();
    const next = refitted(view, base, now);
    if (aim?.view === view) aim.view = next;
    apply(next);
    base = now.base;
  };
  const setRatio = (value) => {
    ratio = value;
    pic.style.setProperty("--ratio", value);
  };
  const setOriginal = (next) => {
    original = next;
    note.hidden = next === "none";
    note.textContent = ORIGINAL_TEXTS[next] ? t(ORIGINAL_TEXTS[next]) : "";
  };
  const stop = () => {
    loading?.abort();
    loading = wish = null;
  };

  function zoomBy(factor, point = { x: 0, y: 0 }) {
    wish = null;
    if (!shown) return;
    const now = geometry();
    const part = keepsAim(aim, view, point) ? aim.part : partAt(view, point, now.base);
    apply(zoomed(view, view.zoom * factor, point, now, part));
    aim = { point, part, view };
    if (needsOriginal(view, original)) loadOriginal();
  }

  /** What a double click wanted, now that the original is there or will not come. */
  function fulfil() {
    if (!wish) return;
    const now = geometry();
    const { point, part } = wish;
    wish = null;
    apply(zoomed(view, doubleClickZoom(view, original, now), point, now, part));
  }

  async function loadOriginal() {
    const image = el("img", { class: "m-lb-original", alt: "", draggable: "false", decoding: "sync" });
    loading = new AbortController();
    const { signal } = loading;
    signal.addEventListener("abort", () => image.removeAttribute("src"));
    setOriginal("loading");
    missing = null;
    try {
      const response = await fetch(url, { signal });
      if (!response.ok) {
        missing = (await response.json().catch(() => null))?.detail?.code ?? null;
        throw new Error(`HTTP ${response.status}`);
      }
      await response.blob(); // all of it: the browser then has the picture in its cache (no blob: address, see the CSP)
      image.src = url;
      await image.decode();
    } catch {
      if (signal.aborted) return;
      setOriginal("failed");
      fulfil();
      return;
    }
    if (signal.aborted) return; // another picture by now, or none
    const size = { w: image.naturalWidth, h: image.naturalHeight };
    setRatio(swappedRatio(shown, size));
    shown = size;
    setOriginal("shown");
    pic.replaceChildren(image); // decoded, so there is always one of the two
    refit();
    fulfil();
  }

  preview.addEventListener("load", () => {
    if (!preview.naturalWidth) return; // closed meanwhile
    shown = { w: preview.naturalWidth, h: preview.naturalHeight };
    setRatio(shown.w / shown.h);
    pic.hidden = false;
    base = geometry().base;
  });
  new ResizeObserver(() => {
    if (!frame.offsetWidth) stop(); // closed, or taken out of the page without being closed
    else if (shown) refit();
  }).observe(frame);

  pic.addEventListener("dragstart", (event) => event.preventDefault());
  pic.addEventListener("dblclick", (event) => {
    if (!shown) return;
    const now = geometry();
    const point = pointOf(event);
    const zoom = doubleClickZoom(view, original, now);
    wish = zoom === null ? { point, part: partAt(view, point, now.base) } : null;
    if (zoom !== null) apply(zoomed(view, zoom, point, now));
    else if (original === "idle") loadOriginal();
  });
  let last = null; // where the mouse was while it moves the picture
  pic.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    pic.setPointerCapture(event.pointerId); // also outside of the window
    pic.classList.add("dragging");
    last = { x: event.clientX, y: event.clientY };
  });
  pic.addEventListener("pointermove", (event) => {
    if (!last || !shown) return;
    const now = geometry();
    apply(clamped({ ...view, x: view.x + event.clientX - last.x, y: view.y + event.clientY - last.y }, now.base, now.frame));
    last = { x: event.clientX, y: event.clientY };
  });
  pic.addEventListener("lostpointercapture", () => {
    last = null;
    pic.classList.remove("dragging");
  });

  return {
    frame, note, zoomBy,
    wheel(event) {
      const point = pointOf(event);
      if (event.deltaY && (pic.contains(event.target) || keepsAim(aim, view, point))) zoomBy(wheelFactor(event), point);
    },
    /** The whole picture again. */
    reset() {
      wish = null;
      apply(FITTED);
    },
    forget: () => (wish = null),
    /** The source is back: an original that was missing for want of it comes now if zoomed, else with the next zoom. The view stays. */
    again() {
      if (original !== "failed" || !SOURCE_AWAY.includes(missing)) return;
      setOriginal("idle");
      if (needsOriginal(view, original)) loadOriginal();
    },
    show(item) {
      stop();
      shown = null;
      url = item.original;
      setOriginal(url ? "idle" : "none");
      apply(FITTED);
      pic.replaceChildren(preview);
      preview.src = item.src;
    },
    clear() {
      stop();
      shown = null;
      setOriginal("none");
      apply(FITTED);
      preview.removeAttribute("src");
      pic.replaceChildren(preview);
      pic.hidden = true;
    },
  };
}

function buildLightbox() {
  const picture = buildPicture();
  const caption = el("p", { class: "m-lb-caption", id: "m-lb-caption" });
  const prev = el("button", { class: "btn icon-btn m-lb-prev", type: "button", "aria-label": t("mPrevFrame"), title: t("mPrevFrame") }, icon("prev"));
  const next = el("button", { class: "btn icon-btn m-lb-next", type: "button", "aria-label": t("mNextFrame"), title: t("mNextFrame") }, icon("next"));
  const close = el("button", { class: "btn icon-btn m-lb-close", type: "button", "aria-label": t("mCloseZoom"), title: t("mCloseZoom") }, icon("close"));
  const stage = el("div", { class: "m-lb-stage" }, prev, el("figure", { class: "m-lb-figure" }, picture.frame, el("div", { class: "m-lb-text" }, caption, picture.note)), next);
  const dialog = el("dialog", { class: "m-lightbox", "aria-label": t("mLightbox"), "aria-describedby": "m-lb-caption" }, close, stage);
  const lb = { dialog, prev, next, items: [], index: 0, opener: null, again: picture.again };
  const show = (index) => {
    lb.index = index;
    const item = lb.items[index];
    picture.show(item);
    caption.textContent = item.label;
    prev.hidden = next.hidden = lb.items.length < 2;
    prev.disabled = lb.index === 0;
    next.disabled = lb.index === lb.items.length - 1;
    // a disabled button swallows the arrow keys
    if (document.activeElement === prev && prev.disabled) next.focus();
    if (document.activeElement === next && next.disabled) prev.focus();
  };
  const turn = (step) => {
    const index = Math.max(0, Math.min(lb.items.length - 1, lb.index + step));
    if (index === lb.index) picture.reset(); // no other picture: keeps the original
    else show(index);
  };
  lb.show = show;
  prev.addEventListener("click", () => turn(-1));
  next.addEventListener("click", () => turn(1));
  close.addEventListener("click", () => dialog.close());

  // the picture fills the frame in its own shape (media.css), so everything beside it is empty space
  let pressed = null; // where the mouse was pressed last
  let dragged = false; // and whether it was moved since: the click at the end of that does not close
  dialog.addEventListener("pointerdown", (event) => {
    pressed = { x: event.clientX, y: event.clientY };
    dragged = false;
  });
  dialog.addEventListener("pointermove", (event) => {
    if (!pressed || dragged || !event.buttons || !isDrag(event.clientX - pressed.x, event.clientY - pressed.y)) return;
    dragged = true;
    picture.forget();
  });
  dialog.addEventListener("click", (event) => {
    if (dragged || event.detail > 1) return; // nor does the second click of a double click
    if (!event.target.closest("button, .m-lb-pic, .m-lb-text")) dialog.close();
  });
  dialog.addEventListener("wheel", (event) => {
    event.preventDefault(); // with Ctrl the browser would zoom the page
    picture.wheel(event);
  }, { passive: false });
  const keys = {
    ArrowLeft: () => turn(-1),
    ArrowRight: () => turn(1),
    "+": () => picture.zoomBy(NOTCH),
    "-": () => picture.zoomBy(1 / NOTCH),
    0: () => picture.reset(),
  };
  dialog.addEventListener("keydown", (event) => {
    if (!Object.hasOwn(keys, event.key) || event.ctrlKey || event.metaKey || event.altKey) return;
    event.preventDefault();
    keys[event.key]();
  });
  dialog.addEventListener("close", () => {
    picture.clear();
    if (lb.opener?.isConnected) lb.opener.focus({ preventScroll: true });
  });
  return lb;
}

function openLightbox(items, index, opener) {
  const lb = shell.lightbox;
  lb.items = items;
  lb.opener = opener;
  lb.show(index);
  lb.dialog.showModal();
  (items.length > 1 ? (lb.next.disabled ? lb.prev : lb.next) : lb.dialog.querySelector(".m-lb-close")).focus();
}

// ------------------------------------------------------------------ basket column
function basketSumText() {
  return t(basket.count === 1 ? "mBasketSumOne" : "mBasketSum", { count: formatNumber(basket.count), size: formatSize(basket.totalSize) });
}

function setBasketOpen(open) {
  state.basketOpen = open;
  shell.basketAside.classList.toggle("open", open);
  shell.basketToggle.setAttribute("aria-expanded", String(open));
}

/** An empty basket is folded, a filled one is not. What the user chose counts until it is filled or emptied again. */
function noteBasket() {
  const empty = !basket.count;
  if (empty === state.basketEmpty) return;
  state.basketEmpty = empty;
  state.basketFolded = empty;
}

function syncBasketFold() {
  const { basketAside, basketFold, galleryBody } = shell;
  const folded = state.basketFolded;
  const active = document.activeElement;
  const inGallery = galleryBody.contains(active);
  const before = inGallery ? active.getBoundingClientRect().top : 0;
  basketAside.classList.toggle("unknown", state.basketEmpty === null); // keeps its place, or a filled one would pop up
  basketAside.classList.toggle("folded", folded);
  basketFold.setAttribute("aria-expanded", String(!folded));
  basketFold.title = `${t(folded ? "mDistExpand" : "mDistCollapse")} – ${t("mBasketCount", { count: formatNumber(basket.count) })}`;
  basketFold.setAttribute("aria-label", basketFold.title);
  // the gallery may have another number of columns now: the button that was just used stays at its height
  const moved = inGallery ? active.getBoundingClientRect().top - before : 0;
  if (moved) window.scrollBy(0, moved);
  if (basketAside.contains(active) && !active.getClientRects().length) basketFold.focus({ preventScroll: true });
}

/** Where the focus goes when what had it in the basket is gone. */
function basketHome() {
  return shell.basketTitle.getClientRects().length ? shell.basketTitle : shell.basketFold;
}

function renderBasket() {
  const items = basket.list();
  shell.basketCount.textContent = shell.basketFoldCount.textContent = formatNumber(items.length);
  shell.basketEmpty.hidden = items.length > 0;
  shell.basketSum.textContent = shell.basketBarSum.textContent = basketSumText();
  shell.toDistribute.disabled = !items.length;
  shell.clearBasket.disabled = !items.length;
  shell.basketList.replaceChildren(...items.map((item) => {
    return el(
      "li",
      { class: "m-basket-item" },
      el("span", { class: "m-thumb small" }, entryThumb(item)),
      el("span", { class: "m-basket-text" },
        el("span", { class: "m-name", title: item.name }, item.name),
        el("small", { title: `${item.sourceName} › ${item.path}` }, `${formatSize(item.size)} · ${item.sourceName}`),
        entryMarks(item)),
      el("button", {
        class: "btn icon-btn small", type: "button", "aria-label": t("mBasketRemove", { name: item.name }), title: t("mBasketRemove", { name: item.name }),
        onclick: (event) => removeFromBasket(item, event.currentTarget),
      }, icon("close")),
    );
  }));
  syncBasketFold();
}

function removeFromBasket(item, button) {
  const buttons = [...shell.basketList.querySelectorAll("button")];
  const index = buttons.indexOf(button);
  basket.remove(item.source, item.path);
  const after = [...shell.basketList.querySelectorAll("button")];
  (after[Math.min(index, after.length - 1)] ?? basketHome()).focus();
}

async function confirmClearBasket() {
  if (!basket.count) return;
  if (!(await confirmDialog(t("mBasketClearConfirm", { count: formatNumber(basket.count) }, { count: basket.count }), t("mBasketClear")))) return;
  basket.clear();
  basketHome().focus();
}

// ------------------------------------------------------------------ step 2: distribute
// Target folders are looked at and remembered, and can be created and renamed. Nothing is copied, moved or deleted.
function targetHref(path) {
  return path ? `#/media/distribute/${encodeURIComponent(path)}` : "#/media/distribute";
}

function driveOf(path) {
  return path.slice(0, 3).toUpperCase(); // "D:\"
}

function folderName(path) {
  return path.length > 3 ? path.slice(path.lastIndexOf("\\") + 1) : path;
}

/** The drive, every folder on the way and the folder itself. */
function pathChain(path) {
  const chain = [driveOf(path)];
  for (const part of path.slice(3).split("\\").filter(Boolean)) {
    const last = chain[chain.length - 1];
    chain.push(last.endsWith("\\") ? last + part : `${last}\\${part}`);
  }
  return chain;
}

const samePath = (a, b) => a.toLowerCase() === b.toLowerCase();

/** A long path whose end stays readable (the ellipsis is at the start). */
function pathText(path, cls = "") {
  return el("span", { class: `m-path ${cls}`, title: path }, `\u200E${path}\u200E`);
}

function browseError(err) {
  const key = { access_denied: "mDistDenied", not_local: "mDistNotLocal", invalid_path: "mPathInvalid", not_found: "mPathNotFound" }[err.code];
  return key ? t(key) : t("error", { message: err.message });
}

function buildDistribute() {
  // left: the basket, wide ...
  const collapse = el("button", { class: "btn small", type: "button", onclick: () => setBasketSmall(true) }, icon("prev"), t("mDistCollapse"));
  const pickAll = el("button", { class: "btn small", type: "button", onclick: pickAllOpen }, t("mDistPickAll"));
  const pickNone = el("button", { class: "btn small", type: "button", onclick: () => { state.dist.picked.clear(); syncPicked(); pickAll.focus(); } }, t("mDistPickNone"));
  const hint = el("p", { class: "m-dist-hint", role: "status" });
  const openTitle = el("h2", { class: "m-dist-sub", id: "m-dist-open", tabindex: "-1" });
  const openList = el("ul", { class: "m-pick-list", "aria-labelledby": "m-dist-open" });
  const openNote = el("p", { class: "m-basket-empty", hidden: true });
  const doneTitle = el("h2", { class: "m-dist-sub", id: "m-dist-done" });
  const doneList = el("ul", { class: "m-pick-list", "aria-labelledby": "m-dist-done" });
  const emptyBack = el("a", { class: "btn primary", href: collectHref() }, icon("prev"), t("mBackToCollect"));
  const empty = el("div", { class: "m-dist-empty", hidden: true }, el("p", {}, t("mDistBasketEmpty")), emptyBack);
  const lists = el("div", { class: "m-dist-lists" }, el("div", { class: "actions" }, pickAll, pickNone), hint, openTitle, openList, openNote, doneTitle, doneList);
  const big = el(
    "section",
    { class: "m-col m-dist-basket", "aria-labelledby": "m-dist-title" },
    el("div", { class: "m-col-head" }, el("h1", { id: "m-dist-title" }, t("mDistTitle")), collapse),
    empty,
    lists,
  );
  // ... or narrow
  const expandCount = el("strong", {});
  const expand = el("button", { class: "btn m-dist-expand", type: "button", title: t("mDistExpand"), onclick: () => setBasketSmall(false) }, expandCount, el("span", {}, `${t("mDistOpenShort")} ›`));
  const smallPicked = el("span", { class: "m-dist-small-picked", role: "status" });
  const smallList = el("ul", { class: "m-dist-small-list", "aria-label": t("mBasket") });
  const smallBack = el("a", { class: "btn m-dist-expand", href: collectHref(), title: t("mBackToCollect"), "aria-label": t("mBackToCollect"), hidden: true }, icon("prev"), el("span", {}, t("mStepCollect")));
  const small = el("section", { class: "m-col m-dist-small", "aria-label": t("mBasket"), hidden: true }, smallBack, expand, smallPicked, smallList);

  // middle: what is in a target folder
  const gallery = el("section", { class: "m-gallery m-dist-gallery panel", "aria-labelledby": "m-target-title", hidden: true });
  dropZone(gallery, () => state.dist.data?.path);

  // right: folders of one local drive
  const drive = el("select", { class: "input", id: "m-dist-drive" });
  drive.addEventListener("change", () => chooseDrive(drive.value));
  const free = el("span", { class: "m-dist-free" });
  const tree = el("ul", { class: "m-tree m-targets" });
  const toOverview = el("a", { class: "btn primary", href: "#/media/overview" }, t("mToOverview"));
  const back = el("a", { class: "btn", href: collectHref() }, t("mBackToCollect"));
  const targets = el(
    "aside",
    { class: "m-col m-dist-targets", "aria-labelledby": "m-targets-title" },
    el("div", { class: "m-col-head" }, el("h2", { id: "m-targets-title" }, t("mDistTargets")), free),
    el("div", { class: "toolbar" }, el("label", { class: "m-sort", for: "m-dist-drive" }, t("mDistDrive")), drive),
    el("nav", { "aria-label": t("mDistTree") }, tree),
    el("div", { class: "actions m-dist-foot" }, back, toOverview),
  );
  [big, small, targets].forEach(watchOverflow);
  const root = el("div", { class: "m-layout m-dist", hidden: true }, big, small, gallery, targets);
  return {
    root, big, small, targets, collapse, pickAll, pickNone, hint, openTitle, openList, openNote, doneTitle, doneList, empty, lists,
    expand, expandCount, smallBack, smallPicked, smallList, gallery, drive, free, tree,
    backs: [back, emptyBack, smallBack], // lead to step 1, see setLast
    rows: new Map(), // basket key -> { row, box } of the files without a target
    thumbs: new Map(), // basket key -> button of the narrow column
    here: [], // "Hierher (n)" buttons of the tree
    folders: new Map(), // folder -> shows a summary in its tile
    hereBig: null, // the same button of the opened folder
  };
}

/** Called by the router; ``target`` is the folder whose content is shown, or null. */
async function openDistribute(target) {
  const s = state.dist;
  const before = s.view;
  s.view = target;
  if (s.edit?.place === "gallery" && target !== before) s.edit = null;
  if (target && !before) s.small = true;
  if (!target) s.small = false;
  if (target && !samePath(target, s.data?.path ?? "")) s.data = null;
  if (target) revealTarget(target);
  renderDistribute();
  if (target) loadTarget(target, { focus: target !== before }); // a listing shown before stays until the new one is there
  if (!target && before) focusIn(shell.dist.tree, `look-${before}`);
  await loadDrives();
  if (!shell?.root.isConnected || shell.dist.root.hidden) return;
  const known = (path) => path && s.drives.some((d) => samePath(d.path, path));
  if (!known(s.drive)) {
    const planned = basket.list().map((e) => e.target && driveOf(e.target)).filter(known);
    chooseDrive(planned.pop() ?? s.drives[0]?.path ?? null);
  } else {
    renderDrives();
  }
}

async function loadDrives() {
  try {
    state.dist.drives = await api("GET", "/api/drives");
  } catch (err) {
    showToast(t("error", { message: err.message }), true);
  }
}

function focusIn(container, key) {
  [...container.querySelectorAll("[data-focus]")].find((node) => node.dataset.focus === key)?.focus();
}

function renderDistribute() {
  renderPickLists();
  renderDrives();
  renderTargets();
  renderTarget();
}

// -- the basket
function setBasketSmall(small) {
  state.dist.small = small;
  syncBasketSmall();
  (small ? shell.dist.expand : shell.dist.collapse).focus();
}

/** Wide or narrow; without files there is only the way back to step 1, narrow beside the content of a folder. */
function syncBasketSmall() {
  const d = shell.dist;
  const viewing = Boolean(state.dist.view);
  const empty = state.basketEmpty === true; // null: not known yet, then nothing is said about it (see media.css)
  const small = empty ? viewing : state.dist.small;
  d.big.hidden = small;
  d.small.hidden = !small;
  d.empty.hidden = d.smallBack.hidden = !empty;
  for (const node of [d.collapse, d.lists, d.expand, d.smallPicked, d.smallList]) node.hidden = empty;
  d.root.classList.toggle("viewing", viewing);
  d.root.classList.toggle("no-files", empty);
  d.root.classList.toggle("unknown", state.basketEmpty === null);
}

function openItems() {
  return basket.list().filter((item) => !item.target);
}

function keyOf(item) {
  return basketKey(item.source, item.path);
}

/** Warnings of a basket entry: its source is gone, or the file is. */
function entryMarks(item) {
  if (isOffline(item)) return el("small", { class: "m-offline" }, t("mDisconnected"));
  return item.indexed === false ? el("small", { class: "m-offline" }, t("mNotInIndex")) : null;
}

function entryThumb(item, turn) {
  return thumb(item.source, item.path, item.kind, { offline: isOffline(item), cached: true, turn }).box;
}

/** The same in step 2. */
function distThumb(item) {
  return entryThumb(item, `${keyOf(item)}\u0000${item.size}`);
}

function renderPickLists() {
  const d = shell.dist;
  const s = state.dist;
  const all = basket.list();
  const open = all.filter((item) => !item.target);
  const done = all.filter((item) => item.target);
  const openKeys = new Set(open.map(keyOf));
  for (const key of [...s.picked]) if (!openKeys.has(key)) s.picked.delete(key);
  d.openTitle.textContent = t("mDistOpen", { count: formatNumber(open.length) });
  d.doneTitle.textContent = t("mDistDone", { count: formatNumber(done.length) });
  d.doneTitle.hidden = !done.length;
  d.openNote.hidden = open.length > 0 || !all.length;
  d.openNote.textContent = t("mDistAllDone");
  d.expandCount.textContent = formatNumber(open.length);
  d.expand.setAttribute("aria-label", t("mDistExpandLabel", { count: formatNumber(open.length) }, { count: open.length }));
  d.rows.clear();
  d.thumbs.clear();

  keepFocus(d.big, () => {
    d.openList.replaceChildren(...open.map((item) => {
      const key = keyOf(item);
      const box = el("input", { type: "checkbox", "aria-label": t("mDistPick", { name: item.name }), "data-focus": `pick-${key}` });
      const row = el(
        "li",
        { class: "m-pick", draggable: "true" },
        box,
        el("span", { class: "m-thumb small" }, distThumb(item)),
        el("span", { class: "m-basket-text" },
          el("span", { class: "m-name", title: item.name }, item.name),
          el("small", { title: `${item.sourceName} › ${item.path}` }, `${formatSize(item.size)} · ${item.sourceName}`),
          entryMarks(item)),
      );
      // the whole row picks; a click on the checkbox has changed it already
      row.addEventListener("click", (event) => pick(key, event.target === box ? box.checked : !box.checked, event.shiftKey));
      dragSource(row, key);
      d.rows.set(key, { row, box });
      return row;
    }));
    d.doneList.replaceChildren(...done.map((item) => el(
      "li",
      { class: "m-pick done" },
      el("span", { class: "m-thumb small" }, distThumb(item)),
      el("span", { class: "m-basket-text" },
        el("span", { class: "m-name", title: item.name }, item.name),
        el("small", { class: "m-to" }, "→ ", pathText(item.target)),
        entryMarks(item)),
      backButton(item, `back-${keyOf(item)}`, () => focusIn(d.big, `pick-${keyOf(item)}`)),
    )));
  });
  keepFocus(d.small, () => {
    d.smallList.replaceChildren(...open.map((item) => {
      const key = keyOf(item);
      const button = el(
        "button",
        { class: "m-thumb", type: "button", draggable: "true", title: `${item.name} · ${formatSize(item.size)}`, "aria-label": t("mDistPick", { name: item.name }), "data-focus": `mini-${key}` },
        distThumb(item),
        el("span", { class: "m-check" }, icon("check")),
      );
      button.addEventListener("click", (event) => pick(key, !s.picked.has(key), event.shiftKey));
      dragSource(button, key);
      d.thumbs.set(key, button);
      return el("li", {}, button);
    }));
  });
  syncPicked();
  syncBasketSmall(); // the first file came or the last one went
}

/** "Zurück": the file loses its target and stays in the basket. */
function backButton(item, focusKey, after) {
  return el("button", {
    class: "btn small", type: "button", "aria-label": t("mDistBackLabel", { name: item.name }), title: t("mDistBackLabel", { name: item.name }), "data-focus": focusKey,
    onclick: () => {
      basket.assign([keyOf(item)], null);
      after();
    },
  }, t("mDistBack"));
}

function pick(key, on, range) {
  const s = state.dist;
  const keys = openItems().map(keyOf);
  const from = range ? keys.indexOf(s.anchor) : -1;
  const to = keys.indexOf(key);
  const affected = from < 0 ? [key] : keys.slice(Math.min(from, to), Math.max(from, to) + 1);
  for (const k of affected) {
    if (on) s.picked.add(k);
    else s.picked.delete(k);
  }
  s.anchor = key;
  syncPicked();
}

function pickAllOpen() {
  state.dist.picked = new Set(openItems().map(keyOf));
  syncPicked();
}

/** The selection into everything that shows it, without rebuilding the lists. */
function syncPicked() {
  const d = shell.dist;
  const { picked } = state.dist;
  const items = openItems().filter((item) => picked.has(keyOf(item)));
  const count = formatNumber(items.length);
  for (const [key, { row, box }] of d.rows) {
    box.checked = picked.has(key);
    row.classList.toggle("picked", box.checked);
  }
  for (const [key, button] of d.thumbs) button.setAttribute("aria-pressed", String(picked.has(key)));
  d.hint.textContent = items.length ? t("mDistPicked", { files: filesText(items) }, { count: items.length }) : t("mDistHint");
  d.smallPicked.textContent = t("mDistPickedShort", { count });
  d.pickAll.disabled = !d.rows.size;
  d.pickNone.disabled = !items.length;
  syncHere(d.here, items);
  if (d.hereBig) {
    d.hereBig.disabled = !items.length;
    d.hereBig.textContent = items.length ? t("mDistHereBig", { files: filesText(items) }) : t("mDistHereNone");
  }
}

/** "Hierher (n)" on these buttons of the tree; counted once for all of them, there can be tens of thousands. */
function syncHere(buttons, items = openItems().filter((item) => state.dist.picked.has(keyOf(item)))) {
  const text = t("mDistHere", { count: formatNumber(items.length) });
  const files = filesText(items);
  for (const { button, name } of buttons) {
    button.hidden = !items.length;
    button.textContent = text;
    button.setAttribute("aria-label", t("mDistHereLabel", { files, name }));
  }
}

// -- assigning
function assignTo(path, keys) {
  const wanted = new Set(keys);
  const items = openItems().filter((item) => wanted.has(keyOf(item)));
  if (!items.length) return;
  basket.assign(items.map(keyOf), path);
  showToast(t("mDistAssigned", { files: filesText(items), target: path }));
}

function dragSource(node, key) {
  node.addEventListener("dragstart", (event) => {
    const { picked } = state.dist;
    const dragged = picked.has(key) ? new Set(picked) : new Set([key]);
    const items = openItems().filter((item) => dragged.has(keyOf(item)));
    state.dist.drag = [...dragged];
    event.dataTransfer.effectAllowed = "copy";
    event.dataTransfer.setData("text/plain", items.map((item) => item.name).join("\n")); // Firefox needs some data
    const badge = el("div", { class: "m-drag-badge" }, filesText(items));
    document.body.append(badge);
    event.dataTransfer.setDragImage(badge, 12, 12);
    setTimeout(() => badge.remove(), 0);
  });
  node.addEventListener("dragend", endDrag);
}

let hotZone = null;

function setHotZone(node) {
  if (hotZone === node) return;
  hotZone?.classList.remove("drop");
  hotZone = node;
  hotZone?.classList.add("drop");
}

function endDrag() {
  state.dist.drag = null;
  setHotZone(null);
}

/** Files of the basket can be dropped on ``node``; nothing from outside is accepted. ``target()`` is its folder. */
function dropZone(node, target) {
  node.addEventListener("dragover", (event) => {
    if (!state.dist.drag || !target()) return;
    event.preventDefault();
    event.stopPropagation();
    event.dataTransfer.dropEffect = "copy";
    setHotZone(node);
  });
  node.addEventListener("dragleave", (event) => {
    if (hotZone === node && !node.contains(event.relatedTarget)) setHotZone(null);
  });
  node.addEventListener("drop", (event) => {
    const keys = state.dist.drag;
    if (!keys) return;
    event.preventDefault();
    event.stopPropagation();
    endDrag();
    if (target()) assignTo(target(), keys);
  });
}

// -- target folders
// A folder can have tens of thousands of subfolders (%TEMP%). Built in one go, their rows blocked the page for seconds.
// Long lists are built in blocks: the first one and those with what has to be there at once come right away, the
// others a bit at a time afterwards, while the page keeps answering. Until then a stand-in of the same height keeps
// their place. Nothing is left out, the order stays.
const TREE_BLOCK = 200; // rows built together
const TREE_SLICE_MS = 30; // building at once, then the page gets its turn
let treeSeq = 0; // the blocks still to be built belong to this drawing of the tree
let rowHeight = 0; // of one row, for the stand-ins
const rowPaths = new WeakMap(); // row of the tree -> its folder

/** ``path`` is ``folder`` or lies inside it (whole names only). */
function inFolder(path, folder) {
  const prefix = folder.endsWith("\\") ? folder : `${folder}\\`;
  return samePath(path, folder) || (path.length > prefix.length && samePath(path.slice(0, prefix.length), prefix));
}

function renderDrives() {
  const d = shell.dist;
  const s = state.dist;
  const current = s.drives.find((x) => s.drive && samePath(x.path, s.drive));
  d.drive.replaceChildren(...s.drives.map((x) => el("option", { value: x.path }, x.label ? `${x.path} ${x.label}` : x.path)));
  if (current) d.drive.value = current.path;
  d.free.textContent = current ? t("mDistFree", { free: formatSize(current.free) }) : "";
}

function chooseDrive(path) {
  state.dist.drive = path;
  renderDrives();
  if (!path) return;
  state.dist.open.add(path);
  renderTargets();
  loadTargetFolders([path], { again: true });
}

/** Opens the way to ``path`` in the tree. */
function revealTarget(path) {
  const s = state.dist;
  s.drive = driveOf(path);
  const chain = pathChain(path);
  const above = chain.slice(0, Math.max(1, chain.length - 1));
  for (const p of above) s.open.add(p);
  loadTargetFolders(above, { reveal: true });
}

async function loadTargetFolders(paths, { again = false, reveal = false } = {}) {
  const s = state.dist;
  const list = async (p) => {
    const before = renames.length;
    let folders = null;
    let error = null;
    try {
      folders = (await api("GET", `/api/media/browse?${query({ path: p, files: "false" })}`)).folders;
    } catch (err) {
      error = browseError(err);
    }
    if (renames.length !== before) { // the answer may know the old names only
      await list(renames.slice(before).reduce((path, [from, to]) => movedPath(path, from, to), p));
    } else if (error) {
      s.errors.set(p, error);
    } else {
      s.children.set(p, folders);
      s.errors.delete(p);
    }
  };
  await Promise.all(paths.filter((p) => again || !s.children.has(p)).map(list));
  if (!shell?.root.isConnected || shell.dist.root.hidden) return;
  renderTargets();
  if (reveal) scrollToTarget();
}

function toggleTarget(path) {
  const { open } = state.dist;
  if (open.has(path)) open.delete(path);
  else open.add(path);
  renderTargets();
  if (open.has(path)) loadTargetFolders([path], { again: true });
}

/** Listed subfolders plus the ones in use (they may be hidden, then the listing leaves them out). */
function targetChildren(path, used) {
  const kids = [...(state.dist.children.get(path) ?? [])];
  const prefix = path.endsWith("\\") ? path : `${path}\\`;
  for (const target of used) {
    if (target.length <= prefix.length || !samePath(target.slice(0, prefix.length), prefix)) continue;
    const name = target.slice(prefix.length).split("\\")[0];
    if (!kids.some((k) => samePath(k.name, name))) kids.push({ name, path: prefix + name });
  }
  return kids;
}

/** Target folder -> number of files planned for it. */
function plannedCounts() {
  const counts = new Map();
  for (const { target } of basket.list()) if (target) counts.set(target, (counts.get(target) ?? 0) + 1);
  return counts;
}

function renderTargets() {
  const d = shell.dist;
  const s = state.dist;
  const seq = ++treeSeq;
  const planned = plannedCounts();
  const used = [...planned.keys()].concat(s.view ?? []);
  // there at once: the opened folder, the one being named, the row with the focus and the rows of open folders
  const active = document.activeElement;
  const focused = active && d.tree.contains(active) ? rowPaths.get(active.closest(".m-target-row")) : null;
  const wanted = [s.view, s.edit?.place === "tree" ? s.edit.path : null, focused].filter(Boolean);
  const now = (k) => s.open.has(k.path) || wanted.some((p) => inFolder(p, k.path));
  const later = []; // [stand-in, folders]
  let measured = false;
  d.here = [];
  const standIn = (block) => {
    if (!measured) rowHeight = d.tree.querySelector(".m-target-row")?.offsetHeight || rowHeight; // the old rows are still there
    measured = true;
    const li = el("li", { class: "m-target-later", "aria-hidden": "true", style: rowHeight ? { height: `${block.length * rowHeight}px` } : null });
    later.push([li, block]);
    return li;
  };
  const rows = (kids) => {
    const out = [];
    for (let i = 0; i < kids.length; i += TREE_BLOCK) {
      const block = kids.slice(i, i + TREE_BLOCK);
      if (i && !block.some(now)) out.push(standIn(block));
      else out.push(...block.map((k) => node(k.name, k.path, "dir")));
    }
    return out;
  };
  const build = () => {
    if (seq !== treeSeq || !d.tree.isConnected) return; // drawn again meanwhile, or the page was left
    const end = performance.now() + TREE_SLICE_MS;
    const from = d.here.length;
    do {
      const [li, block] = later.shift();
      li.replaceWith(...block.map((k) => node(k.name, k.path, "dir")));
    } while (later.length && performance.now() < end);
    syncHere(d.here.slice(from));
    if (later.length) setTimeout(build, 0);
  };
  const node = (name, path, symbol) => {
    const isOpen = s.open.has(path);
    const kids = targetChildren(path, used);
    const leaf = s.children.has(path) && !kids.length;
    const count = planned.get(path);
    const label = [
      icon("chevron", `icon m-target-chevron${leaf ? " none" : ""}`),
      icon(symbol, "icon kind-dir"),
      el("span", { class: "m-tree-name", title: path }, name),
      count ? el("span", { class: "m-target-count", title: t("mDistPlanned", { count: formatNumber(count) }) },
        el("span", { "aria-hidden": "true" }, formatNumber(count)), el("span", { class: "sr-only" }, t("mDistPlanned", { count: formatNumber(count) }))) : null,
    ];
    const main = leaf
      ? el("span", { class: "m-target-name" }, label)
      : el("button", { class: "m-target-name", type: "button", "aria-expanded": String(isOpen), "data-focus": `tgt-${path}`, onclick: () => toggleTarget(path) }, label);
    const look = el("a", {
      class: "btn icon-btn small", href: targetHref(path), title: t("mDistLook", { name }), "aria-label": t("mDistLook", { name }),
      "aria-current": s.view && samePath(s.view, path) ? "true" : null, "data-focus": `look-${path}`,
    }, icon("eye"));
    const here = el("button", { class: "btn small primary m-here", type: "button", hidden: true });
    here.addEventListener("click", () => {
      assignTo(path, [...s.picked]);
      focusIn(d.tree, `look-${path}`); // the button is gone with the selection
    });
    d.here.push({ button: here, name });
    const change = path === s.drive
      ? editButton("new", "tree", path, icon("plus"))
      : editButton("rename", "tree", path, icon("pencil"));
    let row = nameForm("rename", "tree", path);
    if (!row) {
      row = el("div", { class: `m-target-row${s.view && samePath(s.view, path) ? " active" : ""}` }, main, here, change, look);
      rowPaths.set(row, path);
      dropZone(row, () => path);
    }
    const added = isOpen ? nameForm("new", "tree", path) : null;
    let below = null;
    if (added) below = el("ul", {}, el("li", {}, added), rows(kids));
    else if (isOpen && kids.length) below = el("ul", {}, rows(kids));
    else if (isOpen && s.errors.has(path)) below = el("p", { class: "m-status-note" }, s.errors.get(path));
    else if (isOpen && !s.children.has(path)) below = el("p", { class: "m-status-note" }, t("loading"));
    else if (isOpen && path === s.drive) below = el("p", { class: "m-status-note" }, t("mDistNoSubfolders"));
    return el("li", {}, row, below);
  };
  keepFocus(d.tree, () => {
    const drive = s.drives.find((x) => s.drive && samePath(x.path, s.drive));
    fill(d.tree, s.drive ? node(drive?.label ? `${drive.label} (${s.drive.slice(0, 2)})` : s.drive, s.drive, "drive") : null);
  });
  if (later.length) {
    if (!rowHeight) { // the first rows ever: nothing to keep in place yet
      rowHeight = d.tree.querySelector(".m-target-row")?.offsetHeight ?? 0;
      for (const [li, block] of later) li.style.height = `${block.length * rowHeight}px`;
    }
    setTimeout(build, 0);
  }
  syncPicked();
}

// -- creating and renaming folders: the name is typed in place, the server says what is wrong with it
const FOLDER_URL = "/api/media/browse/folder";
const FOLDER_ERRORS = {
  name_empty: "mNameEmpty",
  name_control_character: "mNameControl",
  name_forbidden_character: "mNameForbidden",
  name_leading_space: "mNameLeadingSpace",
  name_trailing: "mNameTrailing",
  name_reserved: "mNameReserved",
  name_too_long: "mNameTooLong",
  name_exists: "mNameExists",
  path_too_long: "mFolderPathTooLong",
  invalid_path: "mFolderPathInvalid",
  not_local: "mDistNotLocal",
  not_found: "mFolderGone",
  drive_root: "mFolderDrive",
  link_folder: "mFolderLink",
  system_folder: "mFolderSystem",
  on_phone: "mFolderOnPhone",
  app_folder: "mFolderApp",
  folder_in_use: "mFolderInUse",
  folder_locked: "mFolderLocked",
  target_not_writable: "mFolderNotWritable",
  insufficient_space: "mFolderDiskFull",
  plan_not_saved: "mFolderPlanNotSaved",
  basket_not_saved: "mFolderBasketNotSaved",
};

function folderError(err) {
  return FOLDER_ERRORS[err.code] ? t(FOLDER_ERRORS[err.code]) : t("error", { message: err.message });
}

/** A button that opens the field for a name: ``path`` is the folder to rename, or the one that gets a new folder. */
function editButton(kind, place, path, ...content) {
  const label = t(kind === "new" ? "mFolderNewIn" : "mFolderRenameOf", { name: folderName(path) });
  return el("button", {
    class: `btn small${content.length > 1 ? "" : " icon-btn"}`, type: "button", title: label, "aria-label": label,
    "data-focus": `${kind}-${place}-${path}`, onclick: () => startEdit(kind, place, path),
  }, content);
}

function startEdit(kind, place, path) {
  const s = state.dist;
  const before = s.edit;
  s.edit = { kind, place, path, value: kind === "new" ? "" : folderName(path), error: null };
  if (kind === "new" && place === "tree" && !s.open.has(path)) toggleTarget(path);
  if (before && before.place !== place) renderEdit(before.place);
  renderEdit(place);
  s.edit.input.focus();
  s.edit.input.select();
}

function renderEdit(place) {
  if (!shell?.root.isConnected || shell.dist.root.hidden) return;
  if (place === "tree") renderTargets();
  else renderTarget();
}

/** Back to where the field was opened from. */
function cancelEdit(edit) {
  if (state.dist.edit !== edit || edit.busy) return;
  state.dist.edit = null;
  renderEdit(edit.place);
  focusIn(shell.dist.root, `${edit.kind}-${edit.place}-${edit.path}`);
}

/** The opened field, if it belongs here. It stays the same element however often the rest is drawn again. */
function nameForm(kind, place, path) {
  const { edit } = state.dist;
  if (!edit || edit.kind !== kind || edit.place !== place || !samePath(edit.path, path)) return null;
  if (edit.form && edit.lang === getLang()) return edit.form;
  const create = kind === "new";
  const label = create ? t("mFolderNewIn", { name: folderName(path) }) : t("mFolderRenameName", { name: folderName(path) });
  const ok = t(create ? "mFolderCreate" : "mFolderRename");
  const small = place === "tree";
  const input = el("input", {
    class: "input", type: "text", "aria-label": label, placeholder: create ? t("mFolderNewName") : label, autocomplete: "off", spellcheck: "false",
    "aria-describedby": "m-name-error", "data-focus": "folder-name",
  });
  input.value = edit.value;
  const error = el("p", { class: "m-name-error", id: "m-name-error", role: "alert" });
  const form = el(
    "form",
    { class: "m-name-form", novalidate: true },
    el("div", { class: "m-name-row" },
      icon("dir", "icon kind-dir"),
      input,
      el("button", { class: `btn small primary${small ? " icon-btn" : ""}`, type: "submit", title: ok, "aria-label": ok, "data-focus": "folder-ok" }, small ? icon("check") : ok),
      el("button", {
        class: `btn small${small ? " icon-btn" : ""}`, type: "button", title: t("cancel"), "aria-label": t("cancel"), "data-focus": "folder-cancel", onclick: () => cancelEdit(edit),
      }, small ? icon("close") : t("cancel"))),
    error,
  );
  edit.showError = (err) => {
    edit.error = err;
    error.textContent = err ? folderError(err) : "";
    if (err) input.setAttribute("aria-invalid", "true");
    else input.removeAttribute("aria-invalid");
  };
  edit.showError(edit.error);
  input.addEventListener("input", () => {
    edit.value = input.value;
    if (edit.error) edit.showError(null);
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    submitEdit(edit);
  });
  form.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.isComposing) return;
    event.preventDefault();
    event.stopPropagation();
    cancelEdit(edit);
  });
  Object.assign(edit, { form, input, lang: getLang() });
  return form;
}

async function submitEdit(edit) {
  if (naming) return;
  if (edit.kind === "rename" && edit.value === folderName(edit.path)) {
    cancelEdit(edit);
    return;
  }
  naming = edit.busy = edit.input.readOnly = true;
  try {
    await (edit.kind === "new" ? createFolder(edit) : renameFolder(edit));
  } catch (err) {
    edit.showError(err);
    if (state.dist.edit === edit && edit.form.isConnected && !shell.dist.root.hidden) edit.input.focus();
    else showToast(folderError(err), true); // the user went on already
  } finally {
    naming = edit.busy = edit.input.readOnly = false;
  }
}

async function createFolder(edit) {
  const s = state.dist;
  const { path } = await api("POST", FOLDER_URL, { parent: edit.path, name: edit.value });
  showToast(t("mFolderCreated", { path }));
  const wanted = s.edit === edit && shell?.root.isConnected && !shell.dist.root.hidden; // or the user went on already
  if (wanted) s.edit = null;
  loadTargetFolders([edit.path], { again: true });
  if (wanted) location.hash = targetHref(path);
}

async function renameFolder(edit) {
  const s = state.dist;
  const old = edit.path;
  const parent = pathChain(old).at(-2);
  let moved = 0;
  let unsaved = false;
  const now = await basket.renameTarget(old, async () => {
    let path;
    try {
      ({ path, moved } = await api("PATCH", FOLDER_URL, { path: old, name: edit.value }));
    } catch (err) {
      if (err.code !== "renamed_not_saved") throw err;
      unsaved = true;
      path = (parent.endsWith("\\") ? parent : `${parent}\\`) + edit.value;
    }
    folderRenamed(old, path);
    if (s.edit === edit) s.edit = null;
    return path;
  });
  const name = folderName(now);
  if (unsaved) showToast(t("mFolderRenamedNotSaved", { name }), true);
  else showToast(t(moved === 1 ? "mFolderRenamedOne" : moved ? "mFolderRenamedMany" : "mFolderRenamed", { name, count: formatNumber(moved) }));
  if (!shell?.root.isConnected || shell.dist.root.hidden) return;
  if (s.view) history.replaceState(null, "", targetHref(s.view));
  const lost = edit.form.contains(document.activeElement) || document.activeElement === document.body;
  renderDistribute();
  if (lost) focusIn(shell.dist.root, `rename-${edit.place}-${now}`);
  loadTargetFolders([parent], { again: true });
  if (s.view) loadTarget(s.view); // its previews are handed out for paths
}

/** Everything remembered about the folder and those below it gets the new path. */
function folderRenamed(old, now) {
  const s = state.dist;
  const path = (p) => p && movedPath(p, old, now);
  const folders = (list) => list.map((f) => ({ ...f, path: path(f.path), name: samePath(f.path, old) ? folderName(now) : f.name }));
  const keys = (map, value = (v) => v) => new Map([...map].map(([key, v]) => [path(key), value(v)]));
  renames.push([old, now]);
  s.open = new Set([...s.open].map(path));
  s.children = keys(s.children, folders);
  s.errors = keys(s.errors);
  s.summaries = keys(s.summaries);
  s.view = path(s.view);
  if (s.data) s.data = { ...s.data, path: path(s.data.path), parent: path(s.data.parent), name: folderName(path(s.data.path)), folders: folders(s.data.folders) };
  if (s.edit) s.edit.path = path(s.edit.path);
  targetRenamed(path);
}

// -- the content of one target folder
async function loadTarget(path, { focus = false } = {}) {
  const s = state.dist;
  const seq = ++targetSeq;
  s.dataAt = Date.now();
  let data = null;
  let error = null;
  try {
    data = await api("GET", `/api/media/browse?${query({ path })}`);
  } catch (err) {
    error = browseError(err);
  }
  if (seq !== targetSeq || s.view !== path) return;
  s.data = data;
  s.dataError = error;
  if (data) {
    s.children.set(data.path, data.folders);
    if (data.path !== path) { // e.g. typed into the address bar
      s.view = data.path;
      history.replaceState(null, "", targetHref(data.path));
    }
  }
  if (!shell?.root.isConnected || shell.dist.root.hidden) return;
  renderTargets();
  renderTarget();
  if (data) loadSummaries(data, seq);
  if (focus) {
    shell.dist.gallery.querySelector("h2")?.focus();
    scrollToTarget();
  }
}

/** What is in the subfolders, one after the other (the server has to look), until another folder is opened. */
async function loadSummaries(data, seq) {
  const s = state.dist;
  for (const { path } of data.folders) {
    if (seq !== targetSeq || s.view !== data.path || !shell?.root.isConnected || shell.dist.root.hidden) return;
    let summary;
    try {
      summary = await api("GET", `/api/media/browse/summary?${query({ path })}`);
    } catch (err) {
      summary = { error: browseError(err) };
    }
    s.summaries.set(path, summary);
    shell.dist.folders.get(path)?.(summary);
  }
}

function targetFolderTile(folder, planned) {
  const badge = planned ? el("span", { class: "m-badge" }, t("mDistPlanned", { count: formatNumber(planned) })) : null;
  const tile = folderTile({ href: targetHref(folder.path), name: folder.name, focus: `sub-${folder.path}`, badge });
  const show = (summary) => {
    tile.setPicture(summary?.cover ? `/api/media/browse/thumb?${query({ token: summary.cover })}` : null, { onfail: renewTokens });
    if (!summary) {
      tile.setFacts(el("span", { class: "m-size" }, t("mCounting")));
    } else if (summary.error) {
      tile.setFacts(el("span", { class: "m-size", title: summary.error }, summary.error));
    } else if (summary.complete) {
      tile.setFacts(folderCount(summary.media), el("span", { class: "m-size" }, formatSize(summary.bytes)));
    } else {
      tile.setFacts(el("span", { class: "m-size", title: t("mAtLeastHint") }, t("mAtLeast", { files: mediaCount(summary.media), size: formatSize(summary.bytes) })));
    }
  };
  show(state.dist.summaries.get(folder.path));
  shell.dist.folders.set(folder.path, show);
  dropZone(tile.li, () => folder.path);
  return tile.li;
}

/** Brings the opened folder into view inside the tree column, without moving the page. */
function scrollToTarget() {
  const { targets, tree } = shell.dist;
  const row = tree.querySelector(".m-target-row.active")?.getBoundingClientRect();
  const box = targets.getBoundingClientRect();
  if (row && (row.top < box.top || row.bottom > box.bottom)) targets.scrollTop += row.top - box.top - box.height / 3;
}

function renderTarget() {
  const d = shell.dist;
  const s = state.dist;
  d.gallery.hidden = !s.view;
  d.hereBig = null;
  d.folders.clear();
  if (!s.view) {
    d.gallery.replaceChildren();
    return;
  }
  const path = s.data?.path ?? s.view;
  const chain = pathChain(path);
  const parent = chain.length > 1 ? chain[chain.length - 2] : null;
  const head = el(
    "div",
    { class: "m-target-head" },
    el("div", { class: "m-target-title" }, el("h2", { id: "m-target-title", tabindex: "-1" }, path), el("p", { class: "meta" })),
    el("div", { class: "actions" },
      parent ? upLink(targetHref(parent), folderName(parent)) : null,
      s.data ? editButton("new", "gallery", path, icon("plus"), t("mFolderNew")) : null,
      s.data && parent ? editButton("rename", "gallery", path, icon("pencil"), t("mFolderRename")) : null,
      el("a", { class: "btn small", href: targetHref(null), "data-focus": "target-close" }, icon("close"), t("mDistClose"))),
  );
  const form = () => nameForm("new", "gallery", path) ?? nameForm("rename", "gallery", path); // moved, so only inside keepFocus
  if (!s.data) {
    keepFocus(d.gallery, () => fill(d.gallery, head, form(), el("p", { class: s.dataError ? "warning" : "loading" }, s.dataError ?? t("loading"))));
    return;
  }
  const data = s.data;
  const planned = basket.list().filter((item) => item.target === path);
  const plannedSize = planned.reduce((sum, item) => sum + (item.size || 0), 0);
  head.querySelector(".meta").textContent = [
    t("mDistExisting", { count: formatNumber(data.media), size: formatSize(data.bytes) }),
    data.folders.length ? t(data.folders.length === 1 ? "mDistSubCountOne" : "mDistSubCount", { count: formatNumber(data.folders.length) }) : null,
    planned.length ? t("mDistNewCount", { count: formatNumber(planned.length), size: formatSize(plannedSize) }) : null,
  ].filter(Boolean).join(" · ");

  const here = el("button", { class: "btn primary m-here-big", type: "button", "data-focus": "here-big" });
  here.addEventListener("click", () => {
    assignTo(path, [...s.picked]);
    d.gallery.querySelector("h2")?.focus(); // the button is disabled now
  });
  d.hereBig = here;

  const counts = plannedCounts();
  const folderTiles = data.folders.map((f) => targetFolderTile(f, counts.get(f.path)));
  const plannedTiles = planned.map((item) => el(
    "li",
    { class: "m-tile m-planned" },
    el("span", { class: "m-thumb" }, distThumb(item), el("span", { class: "m-badge" }, t("mDistBadge"))),
    el("div", { class: "m-tile-body" },
      el("span", { class: "m-name", title: `${item.sourceName} › ${item.path}` }, item.name),
      entryMarks(item),
      el("div", { class: "m-tile-row" }, el("span", { class: "m-size" }, formatSize(item.size)),
        backButton(item, `tile-back-${keyOf(item)}`, () => d.gallery.querySelector("h2")?.focus()))),
  ));
  const fileTiles = data.files.map((file) => el(
    "li",
    { class: "m-tile" },
    el("span", { class: "m-thumb" },
      picture(`/api/media/browse/thumb?${query({ token: file.token })}`, file.kind, {
        onfail: renewTokens,
        turn: file.thumb ? null : [data.path, file.name, file.size, file.mtime].join("\u0000"), // not the token, which changes
      }).box,
      file.duration != null ? el("span", { class: "m-dur" }, clock(file.duration)) : null),
    el("div", { class: "m-tile-body" },
      el("span", { class: "m-name", title: file.name }, file.name),
      el("div", { class: "m-tile-row m-tile-facts" }, el("span", { class: "m-size" }, formatSize(file.size)), dateCell(file, data))),
  ));
  const tiles = [...folderTiles, ...plannedTiles, ...fileTiles];
  keepFocus(d.gallery, () => fill(
    d.gallery,
    head,
    form(),
    here,
    data.truncated ? el("p", { class: "warning m-note" }, t("mDistTruncated", { count: formatNumber(data.files.length) }, { count: data.files.length })) : null,
    tiles.length ? el("ul", { class: "m-grid" }, tiles) : el("p", { class: "m-basket-empty" }, t("mDistFolderEmpty")),
  ));
  syncPicked();
}

/** Previews of target files are handed out for a limited time: list the folder again after that. */
function renewTokens() {
  const s = state.dist;
  if (s.view && s.data && Date.now() - s.dataAt > TOKENS_FRESH_MS) loadTarget(s.view);
}

// ------------------------------------------------------------------ basket changes
basket.onChange(({ type, keys }) => {
  noteBasket();
  if (!shell?.root.isConnected) return;
  renderBasketViews();
  planChanged();
  const changed = type === "clear" || type === "load" ? [...shell.tiles.keys()] : keys;
  for (const key of changed) {
    const ref = shell.tiles.get(key);
    if (ref) syncTile(ref);
  }
  shell.syncDetailsToggle?.();
});

// ------------------------------------------------------------------ small windows
// There the details lie over the gallery, below the top bar (whose height depends on the width).
const smallWindow = window.matchMedia("(max-width: 1150px)"); // as in media.css
const topbar = document.querySelector(".topbar");
new ResizeObserver(() => document.documentElement.style.setProperty("--topbar-height", `${topbar.offsetHeight}px`)).observe(topbar);

/** Escape closes what lies on top: the opened basket, then the details. */
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || event.repeat || event.defaultPrevented || !smallWindow.matches || !shell?.root.isConnected || shell.collect.hidden) return;
  if (document.querySelector("dialog[open]") || event.target.closest?.("select")) return; // they close themselves
  if (state.basketOpen) {
    const focused = shell.basketAside.contains(document.activeElement);
    setBasketOpen(false);
    if (focused) shell.basketToggle.focus();
  } else if (state.selected) {
    closeDetails();
  }
});

/** Another folder, step or page: the player belongs to the one before, and none comes up there later. */
window.addEventListener("hashchange", () => {
  closePlayer();
  if (state.selected) state.selected.wish = null;
});

/** Another tab may have changed the plan meanwhile. */
function reloadPlan() {
  if (document.visibilityState === "visible" && shell?.root.isConnected) basket.load();
}
window.addEventListener("focus", reloadPlan);
document.addEventListener("visibilitychange", reloadPlan);
