// Media area ("Medien"): step 1 "Sammeln" - sources, folder tree, gallery,
// details with stills, enlarged view and the collecting basket.
// Steps 2 and 3 are placeholders for now.
import { formatDuration, formatNumber, formatSize, formatTime, getLang, t } from "./i18n.js";
import { api, el, icon, reveal, showToast } from "./ui.js";
import { basket, basketKey } from "./basket.js";

const view = document.getElementById("view");
const crumbs = document.getElementById("crumbs");

const POLL_BUSY_MS = 1000;
const POLL_IDLE_MS = 4000;
const SOURCES_EVERY = 4; // idle polls between two reloads of the source list (device plugged in?)
const RETRY_PER_POLL = 24; // failed tiles re-requested per poll while previews are being made
const FRAME_COUNT = 6;

// State that survives navigation inside the media area (and language switches).
const state = {
  sources: [],
  sourcesJson: "",
  sourceId: null,
  path: "",
  sort: "auto",
  mode: "grid",
  folder: null, // last /api/media/folder answer for sourceId + path
  children: new Map(), // "source\0path" -> subfolders (from folder answers)
  expanded: new Map(), // source id -> Set of open folder paths
  selected: null, // { source, path, folderPath, file } shown in the details panel
  previews: null, // last /api/media/previews answer
  build: null, // last build status of /api/media/index
  lastBuild: null, // finished build worth a note
};

let shell = null; // DOM of the media area while it is shown
let folderSeq = 0;
let detailsSeq = 0;
let retryCounter = 0;

// ------------------------------------------------------------------ helpers
const running = (s) => Boolean(s) && ["pending", "running", "transferring", "rendering"].includes(s.state);

function relPath(folder, name) {
  return folder ? `${folder}/${name}` : name;
}

function mediaHref(sourceId, path = "") {
  const tail = path ? `/${path.split("/").map(encodeURIComponent).join("/")}` : "";
  return `#/media/${encodeURIComponent(sourceId)}${tail}`;
}

function parseRoute(rest) {
  const parts = rest.split("/").filter(Boolean);
  if (parts[0] === "distribute" || parts[0] === "overview") return { step: parts[0] };
  if (!parts.length) return { step: "collect", sourceId: null, path: "" };
  try {
    return { step: "collect", sourceId: decodeURIComponent(parts[0]), path: parts.slice(1).map(decodeURIComponent).join("/") };
  } catch {
    return { step: "collect", sourceId: null, path: "" };
  }
}

/** replaceChildren that skips null/false (like el). */
function fill(node, ...children) {
  node.replaceChildren(...children.flat().filter((child) => child != null && child !== false));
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

function bar() {
  const fill = el("span", { class: "bar-fill", style: { width: "0%" } });
  return { node: el("span", { class: "bar level-neutral", "aria-hidden": "true" }, fill), fill };
}

/** Re-runs ``render`` and puts the focus back on the element with the same data-focus key. */
function keepFocus(container, render) {
  const active = document.activeElement;
  const key = active && container.contains(active) ? active.dataset.focus : null;
  render();
  if (key) [...container.querySelectorAll("[data-focus]")].find((node) => node.dataset.focus === key)?.focus({ preventScroll: true });
}

function errorText(err) {
  const map = {
    not_indexed: "mNotIndexed",
    source_disconnected: "mDisconnectedLong",
    not_cached: "mNotCached",
    index_outdated: "mIndexOutdated",
    device_busy: "mDeviceBusy",
    device_error: "mDeviceError",
    ffmpeg_missing: "mFfmpegMissing",
    frames_job_running: "mFramesBusy",
    previews_running: "mPreviewsBusy",
    media_index_running: "mIndexBusy",
    insufficient_space: "mNoSpace",
  };
  return map[err.code] ? t(map[err.code]) : t("error", { message: err.message });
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
      if (opener?.isConnected) opener.focus();
      resolve(dialog.returnValue === "ok");
    });
    document.body.append(dialog);
    dialog.showModal();
    cancel.focus();
  });
}

// ------------------------------------------------------------------ entry
/** Called by the router for "#/media..." (``rest`` is what follows "#/media"). */
export function renderMedia(rest) {
  const route = parseRoute(rest);
  if (!shell || !shell.root.isConnected || shell.lang !== getLang()) buildShell();
  showStep(route.step);
  if (route.step !== "collect") {
    renderCrumbs();
    document.title = `${t(route.step === "distribute" ? "mStepDistribute" : "mStepOverview")} – ${t("media")} – SizeSeekerWeb`;
    return;
  }
  if (route.sourceId) {
    openFolder(route.sourceId, route.path);
    return;
  }
  // "#/media": the last source, else the first indexed and connected one
  shell.sourcesReady.then(() => {
    if (!/^#\/media\/?$/.test(location.hash)) return; // moved on meanwhile
    const pick = sourceById(state.sourceId)
      || state.sources.find((s) => s.index && s.connected)
      || state.sources.find((s) => s.connected)
      || state.sources[0];
    if (!pick) {
      renderCrumbs();
      shell.galleryBody.replaceChildren(el("p", { class: "empty" }, t("mNoSources")));
      return;
    }
    const path = pick.id === state.sourceId ? state.path : "";
    history.replaceState(null, "", mediaHref(pick.id, path));
    openFolder(pick.id, path);
  });
}

function buildShell() {
  const steps = [
    ["collect", "#/media", "mStepCollect", 1],
    ["distribute", "#/media/distribute", "mStepDistribute", 2],
    ["overview", "#/media/overview", "mStepOverview", 3],
  ].map(([key, href, label, n]) => {
    const count = key === "collect" ? el("span", { class: "m-step-count" }) : null;
    const link = el("a", { class: "m-step", href, "data-step": key }, el("span", { class: "m-step-num" }, String(n)), t(label), count);
    return { key, link, count };
  });
  const stepNav = el("nav", { class: "m-steps", "aria-label": t("mStepsLabel") }, steps.map((s) => s.link));

  // left: sources, status, tree, add folder, notes
  const sourceList = el("ul", { class: "m-source-list" });
  const refreshSources = el(
    "button",
    { class: "btn icon-btn small", type: "button", title: t("mRefreshSources"), "aria-label": t("mRefreshSources"), onclick: () => loadSources(true) },
    icon("refresh"),
  );
  const status = buildStatus();
  const tree = el("ul", { class: "m-tree" });
  const sourceBody = el("div", { class: "m-source-body" }, status.root, el("nav", { "aria-label": t("mFolders") }, tree));
  const addInput = el("input", {
    class: "input", type: "text", id: "m-add-path", placeholder: t("mAddFolderPlaceholder"), autocomplete: "off", spellcheck: "false",
  });
  const addForm = el(
    "form",
    { class: "m-add-form", onsubmit: (event) => { event.preventDefault(); addFolder(addInput); } },
    el("label", { for: "m-add-path" }, t("mAddFolder")),
    el("div", { class: "m-add-row" }, addInput, el("button", { class: "btn", type: "submit" }, icon("plus"), t("mAdd"))),
  );
  const ffmpegNote = el("p", { class: "warning m-note", role: "note", hidden: true }, t("mFfmpegMissing"));
  const cacheText = el("span", {});
  const cacheButton = el("button", { class: "btn small", type: "button", onclick: clearCache }, t("mCacheClear"));
  const sourcesAside = el(
    "aside",
    { class: "m-col m-sources", "aria-labelledby": "m-sources-title" },
    el("div", { class: "m-col-head" }, el("h2", { id: "m-sources-title" }, t("mSources")), refreshSources),
    sourceList,
    addForm,
    ffmpegNote,
    el("div", { class: "m-cache" }, cacheText, cacheButton),
  );

  // middle: gallery
  const title = el("h1", { id: "m-folder-title" });
  const meta = el("p", { class: "meta" });
  const offline = el("p", { class: "warning m-note", role: "note", hidden: true }, t("mOfflineNote"));
  const gridButton = el("button", { type: "button", "aria-pressed": "true", onclick: () => setMode("grid") }, icon("grid"), t("mViewGrid"));
  const listButton = el("button", { type: "button", "aria-pressed": "false", onclick: () => setMode("list") }, icon("list"), t("mViewList"));
  const sortSelect = el(
    "select",
    { class: "input", id: "m-sort" },
    [["auto", "mSortAuto"], ["name", "mSortName"], ["date", "mSortDate"], ["size", "mSortSize"]].map(([value, key]) => el("option", { value }, t(key))),
  );
  sortSelect.addEventListener("change", () => {
    state.sort = sortSelect.value;
    loadFolder({ keep: true });
  });
  const addAll = el("button", { class: "btn", type: "button", onclick: addAllVideos }, icon("plus"), t("mAddAllVideos"));
  const toolbar = el(
    "div",
    { class: "toolbar m-toolbar" },
    el("div", { class: "m-seg", role: "group", "aria-label": t("mViewLabel") }, gridButton, listButton),
    el("label", { class: "m-sort", for: "m-sort" }, t("sort")),
    sortSelect,
    addAll,
  );
  const chip = el("p", { class: "m-chip", hidden: true });
  const subfolders = el("ul", { class: "m-subfolders", hidden: true });
  const galleryBody = el("div", { class: "m-gallery-body" });
  const gallery = el(
    "section",
    { class: "m-gallery", "aria-labelledby": "m-folder-title" },
    el("div", { class: "m-gallery-head" }, title, meta),
    offline,
    toolbar,
    chip,
    subfolders,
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
  const basketAside = el(
    "aside",
    { class: "m-col m-basket", "aria-labelledby": "m-basket-title" },
    el("div", { class: "m-col-head" }, basketTitle, basketCount),
    basketEmpty,
    basketList,
    el("div", { class: "m-basket-foot" }, basketSum, toDistribute, clearBasket),
  );

  const collect = el("div", { class: "m-layout" }, sourcesAside, gallery, details, basketAside);
  const later = el("section", { class: "panel m-later", hidden: true });

  const lightbox = buildLightbox();
  const root = el("div", { class: "media" }, stepNav, collect, later, lightbox.dialog);

  shell = {
    root, lang: getLang(), steps, collect, later, sourcesAside, sourceList, sourceBody, status, tree, addInput, ffmpegNote, cacheText, cacheButton,
    title, meta, offline, gridButton, listButton, sortSelect, addAll, chip, subfolders, galleryBody,
    details, basketCount, basketEmpty, basketList, basketSum, toDistribute, clearBasket, basketTitle, lightbox,
    tiles: new Map(), // basket key -> tile refs of the shown folder
    failed: new Map(), // basket key -> tile refs whose picture did not load
    heads: new Map(), // recording key -> info line of its heading
    pollTimer: null, polls: 0,
    sourcesReady: null,
  };
  view.replaceChildren(root);
  view.focus({ preventScroll: true });

  sortSelect.value = state.sort;
  syncMode();
  renderSources();
  renderBasket();
  shell.sourcesReady = loadSources(true);
  const me = shell;
  me.sourcesReady.then(() => {
    if (me === shell && state.selected && me.details.hidden) renderDetails(); // e.g. after a language switch
  });
  if (state.previews) updateNotes(state.previews);
  poll();
}

function showStep(step) {
  for (const s of shell.steps) {
    if (s.key === step) s.link.setAttribute("aria-current", "step");
    else s.link.removeAttribute("aria-current");
  }
  shell.collect.hidden = step !== "collect";
  shell.later.hidden = step === "collect";
  if (step !== "collect") {
    shell.later.replaceChildren(
      el("h1", {}, t(step === "distribute" ? "mStepDistribute" : "mStepOverview")),
      el("p", { class: "intro" }, t(step === "distribute" ? "mLaterDistribute" : "mLaterOverview")),
      el("p", {}, basketSumText()),
      el("div", { class: "actions" }, el("a", { class: "btn", href: state.sourceId ? mediaHref(state.sourceId, state.path) : "#/media" }, t("mBackToCollect"))),
    );
  }
}

function renderCrumbs() {
  const items = [el("a", { href: "#/media" }, t("media"))];
  const source = sourceById(state.sourceId);
  if (state.sourceId && !shell.collect.hidden) {
    const sep = () => el("span", { class: "sep", "aria-hidden": "true" }, "›");
    const parts = state.path ? state.path.split("/") : [];
    items.push(sep(), parts.length ? el("a", { href: mediaHref(state.sourceId) }, source?.name ?? state.sourceId)
      : el("span", { "aria-current": "page" }, source?.name ?? state.sourceId));
    parts.forEach((part, i) => {
      const path = parts.slice(0, i + 1).join("/");
      items.push(sep(), i === parts.length - 1 ? el("span", { "aria-current": "page" }, part) : el("a", { href: mediaHref(state.sourceId, path) }, part));
    });
  }
  crumbs.replaceChildren(...items);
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
  state.sources = list;
  state.sourcesJson = json;
  if (!shell?.root.isConnected) return;
  renderSources();
  renderCrumbs();
  if (state.sourceId && !shell.collect.hidden) syncTitle();
  if (first) scrollToSource();
  updateIndexBox();
  syncOffline();
}

function sourceKind(s) {
  if (s.type === "mtp") return { icon: "phone", label: t("mTypePhone") };
  if (s.kind === "folder") return { icon: "dir", label: t("mTypeFolder") };
  if (s.drive_type === "removable") return { icon: "usb", label: t("mTypeRemovable") };
  return { icon: "drive", label: t("mTypeDrive") };
}

function renderSources() {
  keepFocus(shell.sourceList, () => {
    if (!state.sources.length) {
      shell.sourceList.replaceChildren(el("li", { class: "empty" }, t(state.sourcesJson ? "mNoSources" : "loading")));
      return;
    }
    shell.sourceList.replaceChildren(...state.sources.map((s) => {
      const kind = sourceKind(s);
      const current = s.id === state.sourceId;
      const space = s.connected && s.total ? ` · ${t("free", { free: formatSize(s.free), total: formatSize(s.total) })}` : "";
      const lines = [el("small", {}, kind.label, space)];
      if (s.kind === "folder") lines.push(el("small", {}, s.path));
      lines.push(el("small", {}, s.index
        ? t("mIndexInfo", { files: formatNumber(s.index.files), time: formatTime(s.index.created_at) })
        : t("mIndexNone")));
      if (!s.connected) lines.push(el("small", { class: "m-offline" }, t("mDisconnected")));
      if (s.indexing) lines.push(el("small", { class: "m-busy" }, t("mIndexingShort")));
      const link = el(
        "a",
        { class: `m-source${current ? " active" : ""}${s.connected ? "" : " offline"}`, href: mediaHref(s.id), "aria-current": current ? "true" : null, "data-focus": `src-${s.id}` },
        icon(kind.icon, "icon m-source-icon"),
        el("span", { class: "m-source-text" }, el("strong", {}, s.name), lines),
      );
      const remove = s.added
        ? el("button", {
          class: "btn icon-btn small", type: "button", title: t("mRemoveFolder", { name: s.name }), "aria-label": t("mRemoveFolder", { name: s.name }),
          "data-focus": `rm-${s.id}`, onclick: () => removeFolder(s),
        }, icon("close"))
        : null;
      // the chosen source carries its index status and folder tree (nodes that live as long as the shell)
      return el("li", {}, el("div", { class: "m-source-item" }, link, remove), current ? shell.sourceBody : null);
    }));
    if (!sourceById(state.sourceId)) shell.sourceList.after(shell.sourceBody);
  });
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
    const key = { invalid_path: "mPathInvalid", not_found: "mPathNotFound", unsupported_folder: "mPathUnsupported" }[err.code];
    showToast(key ? t(key) : t("error", { message: err.message }), true);
    return;
  }
  input.value = "";
  showToast(t("mFolderAdded"));
  await loadSources(true);
  location.hash = mediaHref(item.id);
}

async function removeFolder(source) {
  if (!(await confirmDialog(t("mRemoveConfirm", { name: source.name }), t("mRemove")))) return;
  try {
    await api("DELETE", `/api/media/sources/${encodeURIComponent(source.id)}`);
  } catch (err) {
    showToast(errorText(err), true);
    return;
  }
  showToast(t("mRemoved"));
  for (const key of [...state.children.keys()]) if (key.startsWith(`${source.id}\u0000`)) state.children.delete(key);
  await loadSources(true);
  if (state.sourceId === source.id) {
    state.sourceId = null;
    location.hash = "#/media";
  }
}

// ------------------------------------------------------------------ index + previews status
function buildStatus() {
  const idxSpin = el("span", { class: "mini-spinner", "aria-hidden": "true", hidden: true });
  const idxText = el("span", { class: "index-text" });
  const idxStart = el("button", { class: "btn small", type: "button", "data-focus": "idx-start", onclick: startIndex }, icon("refresh"), el("span", {}));
  const idxCancel = el("button", { class: "btn small", type: "button", hidden: true, "data-focus": "idx-cancel", onclick: () => api("DELETE", "/api/media/index").catch(() => {}).then(kickPoll) }, t("cancel"));
  const idxCurrent = el("p", { class: "m-status-note m-current", hidden: true });
  const idxNote = el("p", { class: "m-status-note", role: "status", hidden: true });
  const prevSpin = el("span", { class: "mini-spinner", "aria-hidden": "true" });
  const prevText = el("span", { class: "index-text" });
  const prevBar = bar();
  const prevCancel = el("button", { class: "btn small", type: "button", "data-focus": "prev-cancel", onclick: () => api("DELETE", "/api/media/previews").catch(() => {}).then(kickPoll) }, t("cancel"));
  const prevLine = el("div", { class: "index-line m-prev-line", hidden: true }, prevSpin, prevText, prevBar.node, prevCancel);
  const prevNote = el("p", { class: "m-status-note", role: "status", hidden: true });
  const root = el(
    "div",
    { class: "m-status" },
    el("div", { class: "index-line" }, idxSpin, idxText, idxStart, idxCancel),
    idxCurrent,
    idxNote,
    prevLine,
    prevNote,
  );
  return { root, idxSpin, idxText, idxStart, idxCancel, idxCurrent, idxNote, prevSpin, prevText, prevBar, prevCancel, prevLine, prevNote };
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

function updateIndexBox() {
  if (!shell) return;
  const s = shell.status;
  const b = state.build;
  const source = sourceById(state.sourceId);
  const busy = running(b);
  s.idxSpin.hidden = !busy;
  s.idxCancel.hidden = !busy;
  s.idxStart.hidden = busy || !source;
  if (busy) {
    s.idxText.hidden = false;
    s.idxText.replaceChildren(
      el("strong", {}, t("mIndexRunning", { name: b.name })),
      el("br"),
      t("mIndexProgress", { folders: formatNumber(b.folders), files: formatNumber(b.files), size: formatSize(b.bytes), elapsed: formatDuration(b.duration) }),
    );
    s.idxCurrent.hidden = !b.current;
    s.idxCurrent.textContent = b.current ? `\u200E${b.current}\u200E` : ""; // rtl ellipsis, like the scan view
    s.idxCurrent.title = b.current;
    s.idxNote.hidden = true;
    return;
  }
  s.idxCurrent.hidden = true;
  s.idxText.hidden = Boolean(source); // the entry of the source above shows its index state
  if (!source) {
    s.idxText.textContent = t("mPickSource");
  } else {
    s.idxStart.lastChild.textContent = t(source.index ? "mIndexAgain" : "mIndexStart");
    s.idxStart.className = source.index ? "btn small" : "btn small primary";
    s.idxStart.disabled = !source.connected;
    s.idxStart.title = source.connected ? "" : t("mDisconnected");
  }
  const last = state.lastBuild;
  const notes = [];
  if (last && last.source === state.sourceId) {
    if (last.state === "done") notes.push(t("mIndexDone", { name: last.name, files: formatNumber(last.files), folders: formatNumber(last.folders), elapsed: formatDuration(last.duration) }));
    if (last.state === "cancelled") notes.push(t("indexCancelled"));
    if (last.state === "error") notes.push(t("indexFailed", { message: last.error }));
    if (last.errors) notes.push(t("mIndexErrors", { count: formatNumber(last.errors) }));
  }
  s.idxNote.textContent = notes.join(" ");
  s.idxNote.hidden = !notes.length;
}

function updatePreviewBox(p) {
  const s = shell.status;
  const run = p.run;
  const name = (id) => sourceById(id)?.name ?? id;
  if (run && running(run)) {
    s.prevLine.hidden = false;
    s.prevText.textContent = t("mPreviewsRunning", { name: name(run.source), done: formatNumber(run.done), total: formatNumber(run.total) });
    s.prevBar.fill.style.width = `${run.total ? (run.done * 100) / run.total : 0}%`;
    const queued = p.pending.length ? t("mPreviewsQueued", { count: p.pending.length }) : "";
    s.prevNote.textContent = queued;
    s.prevNote.hidden = !queued;
    return;
  }
  s.prevLine.hidden = true;
  let note = "";
  // also a run that stopped early while this page was not open
  if (run && (shell.runNote || (run.source === state.sourceId && run.state !== "done"))) {
    if (run.state === "done") note = t("mPreviewsDone", { name: name(run.source), done: formatNumber(run.done), total: formatNumber(run.total) });
    if (run.state === "cancelled") note = t("mPreviewsCancelled", { done: formatNumber(run.done), total: formatNumber(run.total) });
    if (run.state === "error") note = t("mPreviewsFailed", { done: formatNumber(run.done), total: formatNumber(run.total), message: run.error });
  }
  s.prevNote.textContent = note;
  s.prevNote.hidden = !note;
}

function updateNotes(p) {
  shell.ffmpegNote.hidden = p.ffmpeg !== false;
  shell.cacheText.textContent = t("mCache", { size: formatSize(p.cache?.bytes ?? 0), files: formatNumber(p.cache?.files ?? 0) });
}

async function clearCache() {
  if (!(await confirmDialog(t("mCacheConfirm"), t("mCacheClear")))) return;
  try {
    const r = await api("DELETE", "/api/media/cache");
    shell.cacheText.textContent = t("mCache", { size: formatSize(r.cache.bytes), files: formatNumber(r.cache.files) });
    showToast(t("mCacheCleared"));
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
  let idx;
  let prev;
  try {
    [idx, prev] = await Promise.all([api("GET", "/api/media/index"), api("GET", "/api/media/previews")]);
  } catch {
    me.pollTimer = setTimeout(poll, POLL_IDLE_MS);
    return;
  }
  if (me !== shell || !me.root.isConnected) return;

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
    if (b.source === state.sourceId && b.state === "done") loadFolder({ keep: true });
  }
  updateIndexBox();

  // previews
  const oldRun = state.previews?.run;
  state.previews = prev;
  const run = prev.run;
  if (running(run)) {
    me.runBusy = true;
    me.runNote = false;
    if (run.source === state.sourceId && oldRun?.done !== run.done) retryFailed(RETRY_PER_POLL);
  } else if (run && me.runBusy) {
    me.runBusy = false;
    me.runNote = true;
    if (run.source === state.sourceId) {
      retryFailed(Infinity);
      refreshFolderInPlace();
    }
  }
  updatePreviewBox(prev);
  updateNotes(prev);

  const busy = running(b) || running(run) || running(prev.job) || prev.pending.length > 0;
  me.polls = busy ? 0 : me.polls + 1;
  if (!busy && me.polls % SOURCES_EVERY === 0) loadSources();
  me.pollTimer = setTimeout(poll, busy ? POLL_BUSY_MS : POLL_IDLE_MS);
}

// ------------------------------------------------------------------ folder tree
function childKey(source, path) {
  return `${source}\u0000${path}`;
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
  document.title = `${name ? `${name} – ` : ""}${t("media")} – SizeSeekerWeb`;
}

/** Brings the chosen source and its folder tree to the top of the left column. */
function scrollToSource() {
  const item = shell.sourceBody.parentElement;
  if (item?.tagName === "LI") shell.sourcesAside.scrollTop += item.getBoundingClientRect().top - shell.sourcesAside.getBoundingClientRect().top - 12;
}

function openFolder(sourceId, path) {
  const changedSource = sourceId !== state.sourceId;
  const sameFolder = sourceId === state.sourceId && path === state.path && state.folder?.source === sourceId && state.folder?.path === path;
  state.sourceId = sourceId;
  state.path = path;
  renderSources();
  renderCrumbs();
  updateIndexBox();
  syncOffline();
  syncTitle();
  if (changedSource) {
    if (state.previews) updatePreviewBox(state.previews);
    scrollToSource();
  }
  if (!sameFolder || !shell.tiles.size) loadFolder();
  else renderTree();
}

function syncOffline() {
  const source = sourceById(state.sourceId);
  shell.offline.hidden = !source || source.connected || !source.index;
}

async function loadFolder({ keep = false } = {}) {
  const seq = ++folderSeq;
  const { sourceId, path, sort } = state;
  if (!keep) {
    shell.addAll.disabled = true;
    shell.meta.textContent = "";
    shell.chip.hidden = true;
    shell.subfolders.hidden = true;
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
    shell.subfolders.hidden = true;
    shell.meta.textContent = "";
    const source = sourceById(sourceId);
    const actions = [];
    let text = errorText(err);
    if (err.code === "not_indexed") {
      if (source?.connected) actions.push(el("button", { class: "btn primary", type: "button", onclick: startIndex }, icon("refresh"), t("mIndexStart")));
      else text += ` ${t("mDisconnected")}.`;
    } else if (err.status === 404 && path) {
      text = t("mFolderMissing");
      actions.push(el("a", { class: "btn", href: mediaHref(sourceId) }, t("mToRoot")));
    } else if (err.status === 404) {
      text = t("mUnknownSource");
    }
    shell.galleryBody.replaceChildren(el("div", { class: "panel message" }, el("p", {}, text), actions.length ? el("div", { class: "actions" }, actions) : null));
    shell.tree.replaceChildren();
    return;
  }
  if (seq !== folderSeq) return;
  state.folder = data;
  state.children.set(childKey(sourceId, path), data.folders);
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
    t("mFolderStats", { files: formatNumber(data.media), size: formatSize(data.bytes) }),
    data.total_media > data.media ? t("mFolderTotal", { files: formatNumber(data.total_media), size: formatSize(data.total_bytes) }) : null,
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

  // subfolders
  shell.subfolders.replaceChildren(...data.folders.map((f) => el(
    "li",
    {},
    el("a", { class: "btn m-subfolder", href: mediaHref(data.source, f.path) }, icon("dir", "icon kind-dir"), f.name, el("span", { class: "m-tree-count" }, formatNumber(f.total_media))),
  )));
  shell.subfolders.hidden = !data.folders.length;
  shell.subfolders.setAttribute("aria-label", t("mSubfolders"));

  shell.tiles.clear();
  shell.failed.clear();
  shell.heads.clear();
  if (!data.files.length) {
    shell.galleryBody.replaceChildren(el("p", { class: "empty" }, t("mNoMedia")));
    return;
  }
  const ctx = { data, source, offline: !source?.connected };
  keepFocus(shell.galleryBody, () => shell.galleryBody.replaceChildren(state.mode === "grid" ? gridView(ctx) : listView(ctx)));
  syncSelected();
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

/** Picture of a tile/row/basket entry; falls back to a symbol when there is none. */
function thumb(source, path, kind, { offline = false, cached = true, onfail, onload } = {}) {
  const box = el("span", { class: "m-thumb-box" }, icon(kind === "video" ? "video" : "image", "icon m-thumb-icon"));
  if (offline && !cached) return { box, img: null };
  const img = el("img", { src: thumbUrl(source, path), alt: "", loading: "lazy", decoding: "async" });
  img.addEventListener("error", () => {
    img.classList.add("failed"); // not hidden: a lazy picture without a box would never load again
    onfail?.();
  });
  img.addEventListener("load", () => {
    img.classList.remove("failed");
    onload?.();
  });
  box.append(img);
  return { box, img };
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
    group.parts === 1 ? t("mPartsOne") : t("mParts", { count: group.parts }),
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
    const key = heads ? file.group : null;
    let section = sections[sections.length - 1];
    if (!section || section.key !== key) {
      section = { key, files: [] };
      sections.push(section);
    }
    section.files.push(file);
  }
  return el("div", { class: "m-sections" }, sections.map((section) => {
    const group = section.key ? groups.get(section.key) : null;
    let head = null;
    if (group) {
      const info = el("small", {}, groupInfo(data, group));
      shell.heads.set(section.key, info);
      head = el("h2", { class: "m-group-head" }, t("mRecording", { n: String(group.recording).padStart(4, "0") }), info);
    }
    return el("section", { class: "m-section" }, head, el("ul", { class: "m-grid" }, section.files.map((file) => tile(ctx, file))));
  }));
}

function tile(ctx, file) {
  const ref = fileRef(ctx, file);
  const pic = thumb(ctx.data.source, ref.entry.path, file.kind, { offline: ctx.offline, cached: file.thumb, onfail: () => shell.failed.set(ref.key, ref), onload: () => pictureLoaded(ref) });
  ref.img = pic.img;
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

function dateCell(file) {
  if (file.mtime == null) return el("span", { class: "m-date" }, "–");
  const text = formatTime(file.mtime);
  if (!file.date_unreliable) return el("span", { class: "m-date" }, text);
  return el(
    "span",
    { class: "m-date unreliable", title: t("mDateUnreliableHint") },
    `⚠ ${text}`,
    el("small", {}, ` (${t("mDateUnreliable")})`),
  );
}

function listView(ctx) {
  const rows = ctx.data.files.map((file) => {
    const ref = fileRef(ctx, file);
    const pic = thumb(ctx.data.source, ref.entry.path, file.kind, { offline: ctx.offline, cached: file.thumb, onfail: () => shell.failed.set(ref.key, ref), onload: () => pictureLoaded(ref) });
    ref.img = pic.img;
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
      el("td", {}, dateCell(file)),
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
      el("tbody", {}, rows),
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

function retryFailed(limit) {
  let n = 0;
  for (const [key, ref] of shell.failed) {
    if (n++ >= limit) break;
    shell.failed.delete(key);
    if (ref.img) ref.img.src = `${thumbUrl(ref.entry.source, ref.entry.path)}&r=${++retryCounter}`;
  }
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
  showToast(added ? t("mAddedVideos", { count: formatNumber(added) }) : t("mNoNewVideos"));
}

// ------------------------------------------------------------------ details
function openDetails(ref, opener) {
  state.selected = { entry: ref.entry, file: ref.file, folderPath: ref.folderPath };
  shell.detailsOpener = opener;
  shell.detailsKey = ref.key;
  renderDetails();
  syncSelected();
  shell.details.querySelector("h2")?.focus();
}

function closeDetails() {
  state.selected = null;
  detailsSeq++;
  shell.details.hidden = true;
  shell.details.replaceChildren();
  syncSelected();
  const opener = shell.detailsOpener?.isConnected ? shell.detailsOpener : shell.tiles.get(shell.detailsKey)?.open;
  opener?.focus();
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
    [t("mColDate"), dateCell(file)],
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
  const actions = [toggle];
  if (source?.type === "local" && source.connected && source.path) {
    const absolute = `${source.path.replace(/[\\/]+$/, "")}\\${entry.path.replaceAll("/", "\\")}`;
    actions.push(el("button", { class: "btn", type: "button", onclick: () => reveal(absolute) }, icon("reveal"), t("mRevealFolder")));
  }
  fill(
    shell.details,
    el("div", { class: "m-col-head" }, el("h2", { id: "m-details-title", tabindex: "-1", title: entry.name }, entry.name), closeButton),
    media,
    el("dl", { class: "m-info" }, rows.flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, v)])),
    file.date_unreliable ? el("p", { class: "warning m-note", role: "note" }, t("mDateUnreliableHint")) : null,
    el("div", { class: "actions" }, actions),
  );
  shell.details.hidden = false;
  if (file.kind === "video") loadFrames(sel, media, seq);
  else showImage(sel, media);
}

function showImage(sel, box) {
  const url = `/api/media/view?${query({ source: sel.entry.source, path: sel.entry.path })}`;
  const img = el("img", { src: url, alt: "" });
  const button = el("button", { class: "m-zoomable m-image", type: "button", "aria-label": t("mImageZoom") }, icon("image", "icon m-thumb-icon"), img);
  const note = el("p", { class: "m-status-note", hidden: true }, t("mNoImage"));
  img.addEventListener("error", () => {
    img.hidden = true;
    button.disabled = true;
    note.hidden = false;
  });
  button.addEventListener("click", () => openLightbox([{ src: url, label: sel.entry.name }], 0, button));
  box.replaceChildren(button, note);
}

async function loadFrames(sel, box, seq) {
  const { source, path } = sel.entry;
  box.replaceChildren(el("p", { class: "loading m-frames-loading" }, el("span", { class: "mini-spinner", "aria-hidden": "true" }), t("mFramesLoading")));
  let info;
  try {
    const { job } = await api("GET", "/api/media/frames/job");
    if (seq !== detailsSeq) return;
    if (running(job) && job.source === source && job.path === path) {
      watchJob(sel, box, seq);
      return;
    }
    info = await api("GET", `/api/media/frames?${query({ source, path })}`);
  } catch (err) {
    if (seq !== detailsSeq) return;
    const text = err.code === "no_preview" ? t("mNoFrames") : errorText(err);
    const retry = ["device_busy", "device_error"].includes(err.code)
      ? el("button", { class: "btn small", type: "button", onclick: () => loadFrames(sel, box, seq) }, t("mRetry"))
      : null;
    fill(box, el("p", { class: "m-status-note" }, text), retry);
    return;
  }
  if (seq !== detailsSeq) return;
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

async function watchJob(sel, box, seq) {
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
    if (!job || job.source !== sel.entry.source || job.path !== sel.entry.path) {
      loadFrames(sel, box, seq);
      return;
    }
    if (running(job)) {
      text.textContent = job.state === "rendering"
        ? t("mFramesRendering")
        : t("mFramesTransferring", { done: formatSize(job.bytes), total: formatSize(job.total) });
      progress.fill.style.width = `${job.total ? (job.bytes * 100) / job.total : 0}%`;
      await new Promise((resolve) => setTimeout(resolve, 500));
      continue;
    }
    if (job.state === "done") {
      loadFrames(sel, box, seq);
      return;
    }
    const message = job.state === "cancelled" ? t("mFramesCancelled") : t("mFramesFailed", { message: job.error });
    box.replaceChildren(
      el("p", { class: "m-status-note" }, message),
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
function buildLightbox() {
  const img = el("img", { alt: "" });
  const caption = el("p", { class: "m-lb-caption", id: "m-lb-caption" });
  const prev = el("button", { class: "btn icon-btn m-lb-prev", type: "button", "aria-label": t("mPrevFrame"), title: t("mPrevFrame") }, icon("prev"));
  const next = el("button", { class: "btn icon-btn m-lb-next", type: "button", "aria-label": t("mNextFrame"), title: t("mNextFrame") }, icon("next"));
  const close = el("button", { class: "btn icon-btn m-lb-close", type: "button", "aria-label": t("mCloseZoom"), title: t("mCloseZoom") }, icon("close"));
  const stage = el("div", { class: "m-lb-stage" }, prev, el("figure", { class: "m-lb-figure" }, img, caption), next);
  const dialog = el("dialog", { class: "m-lightbox", "aria-label": t("mLightbox"), "aria-describedby": "m-lb-caption" }, close, stage);
  const lb = { dialog, img, caption, prev, next, items: [], index: 0, opener: null };
  const show = (index) => {
    lb.index = Math.max(0, Math.min(lb.items.length - 1, index));
    const item = lb.items[lb.index];
    img.src = item.src;
    caption.textContent = item.label;
    prev.hidden = next.hidden = lb.items.length < 2;
    prev.disabled = lb.index === 0;
    next.disabled = lb.index === lb.items.length - 1;
    // a disabled button swallows the arrow keys
    if (document.activeElement === prev && prev.disabled) next.focus();
    if (document.activeElement === next && next.disabled) prev.focus();
  };
  lb.show = show;
  prev.addEventListener("click", () => show(lb.index - 1));
  next.addEventListener("click", () => show(lb.index + 1));
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog || event.target === stage) dialog.close();
  });
  dialog.addEventListener("keydown", (event) => {
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      show(lb.index - 1);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      show(lb.index + 1);
    }
  });
  dialog.addEventListener("close", () => {
    img.removeAttribute("src");
    if (lb.opener?.isConnected) lb.opener.focus();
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

function renderBasket() {
  const items = basket.list();
  shell.basketCount.textContent = formatNumber(items.length);
  shell.basketEmpty.hidden = items.length > 0;
  shell.basketSum.textContent = basketSumText();
  shell.toDistribute.disabled = !items.length;
  shell.clearBasket.disabled = !items.length;
  for (const s of shell.steps) {
    if (s.count) {
      s.count.textContent = formatNumber(items.length);
      s.count.title = t("mBasketCount", { count: formatNumber(items.length) });
    }
  }
  shell.basketList.replaceChildren(...items.map((item) => {
    const source = sourceById(item.source);
    const pic = thumb(item.source, item.path, item.kind, { offline: source ? !source.connected : true, cached: true });
    return el(
      "li",
      { class: "m-basket-item" },
      el("span", { class: "m-thumb small" }, pic.box),
      el("span", { class: "m-basket-text" },
        el("span", { class: "m-name", title: item.name }, item.name),
        el("small", { title: `${item.sourceName} › ${item.path}` }, `${formatSize(item.size)} · ${item.sourceName}`)),
      el("button", {
        class: "btn icon-btn small", type: "button", "aria-label": t("mBasketRemove", { name: item.name }), title: t("mBasketRemove", { name: item.name }),
        onclick: (event) => removeFromBasket(item, event.currentTarget),
      }, icon("close")),
    );
  }));
}

function removeFromBasket(item, button) {
  const buttons = [...shell.basketList.querySelectorAll("button")];
  const index = buttons.indexOf(button);
  basket.remove(item.source, item.path);
  const after = [...shell.basketList.querySelectorAll("button")];
  (after[Math.min(index, after.length - 1)] ?? shell.basketTitle).focus();
}

async function confirmClearBasket() {
  if (!basket.count) return;
  if (!(await confirmDialog(t("mBasketClearConfirm", { count: formatNumber(basket.count) }), t("mBasketClear")))) return;
  basket.clear();
  shell.basketTitle.focus();
}

basket.onChange(({ type, keys }) => {
  if (!shell?.root.isConnected) return;
  renderBasket();
  const changed = type === "clear" ? [...shell.tiles.keys()] : keys;
  for (const key of changed) {
    const ref = shell.tiles.get(key);
    if (ref) syncTile(ref);
  }
  shell.syncDetailsToggle?.();
});
