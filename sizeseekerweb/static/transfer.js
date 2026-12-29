// Step 3 of the media area, "Übersicht & Ausführen": the plan at a glance, copying and checking
// with progress, the question whether to delete the originals of moved files, and the results.
//
// The server does all of it and goes on without this page, see media_transfer.py. Here a run is only
// shown, as it was started: later changes of the basket are none of its business. Whatever the page
// needs to know about the last run after it was loaded again comes from the server, except for what
// the user said about it ("keep the originals", "back to the plan"), which the browser remembers.
import { formatNumber, formatPercent, formatSize, formatTime, getLang, t } from "./i18n.js";
import { POLL_IDLE_MS, ApiError, api, bar, el, filesText, fill, icon, keepFocus, showToast } from "./ui.js";
import { basket, basketKey } from "./basket.js";
import {
  COPY_REASONS, DELETE_ERRORS, DELETION_ERRORS, ORIGINALS, ORIGINAL_REASONS, PHASES, RUN_ERRORS, START_ERRORS, STATUSES,
  RemainingTime, filePercent, finishedFiles, isConfirmed, isDeleting, isOver, isSaved, phasePart, previewKey, resultGroups, runPercent, textKey,
} from "./transfer_rules.js";

const RUNS = "/api/media/runs";
const POLL_MS = { shown: 500, elsewhere: 1500, offline: 2000 };
const TIMEOUT_MS = 15000; // no answer is as bad as no connection
const FILES_AT_ONCE = 2000; // per request
const ROWS_AT_ONCE = 100; // of a list, more on demand
const OPEN_UP_TO = 40; // files: lists of plans and runs that are open from the start
const STORE = "sizeseeker.run";

const s = {
  visible: false,
  // the plan
  mode: "copy",
  reviewed: false,
  check: null, // last /runs/check answer, null: not known (any more)
  checkError: null,
  checkSeq: 0,
  starting: false,
  startError: null, // the last try to start
  open: new Map(), // target folder -> is its list open? (only those the user opened or closed)
  // the run
  run: undefined, // last status; null: there is none, undefined: not known yet
  files: new Map(), // number -> file
  revision: 0,
  time: new RemainingTime(),
  offline: false,
  lost: null, // { id, over }: the app was started again and does not know the run any more
  // step 2
  preview: null, // last /runs/{id}/delete answer
  previewError: null,
  previewFor: "", // the state of the run it was asked for
  deleting: false, // the request is on its way
  deleteError: null,
};

let host = null; // what media.js lends, see buildTransfer
let dom = null;
let timer = null;
let pollSeq = 0;

// ------------------------------------------------------------------ what the browser remembers of the last run
let memory = {}; // the same until the page is loaded again, in case there is no storage

function remembered() {
  try {
    return JSON.parse(localStorage.getItem(STORE)) ?? memory;
  } catch {
    return memory;
  }
}

/** ``over``: seen finished, ``closed``: back to the plan, ``kept``: the originals are to stay. */
function remember(id, changes) {
  const before = remembered();
  const now = { ...(before.id === id ? before : {}), id, ...changes };
  if (JSON.stringify(now) === JSON.stringify(before)) return;
  memory = now;
  try {
    localStorage.setItem(STORE, JSON.stringify(now));
  } catch { /* storage unavailable */ }
}

function recall(id) {
  const stored = remembered();
  return stored.id === id ? stored : {};
}

// ------------------------------------------------------------------ texts
/** The text for a code of the server. One that is not known here is better than nothing. */
function codeText(texts, code, detail = "") {
  const key = textKey(texts, code);
  if (key) return t(key);
  return t("mWhyUnknown", { code: [code, detail].filter(Boolean).join(", ") || "?" });
}

function filesSum(count, size) {
  return t(count === 1 ? "mBasketSumOne" : "mBasketSum", { count: formatNumber(count), size: formatSize(size) });
}

function originalsSum(count, size) {
  return t(count === 1 ? "mOriginalsOne" : "mOriginals", { count: formatNumber(count), size: formatSize(size) });
}

function remainingText(seconds) {
  if (seconds < 60) return t("mLeftSoon");
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return t(minutes === 1 ? "mLeftMinute" : "mLeftMinutes", { minutes });
  const rounded = Math.round(minutes / 5) * 5;
  return t("mLeftHours", { hours: Math.floor(rounded / 60), minutes: rounded % 60 });
}

/** Leaves alone what says it already: screen readers would read it again. */
function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

// ------------------------------------------------------------------ lists
/** ``render(item)`` for the first items, the others on demand: a run can have 10,000 files. */
function longList(items, render, cls = "m-run-files") {
  const list = el("ul", { class: cls, tabindex: "-1" });
  const button = el("button", { class: "btn small m-run-more", type: "button" });
  const more = () => {
    list.append(...items.slice(list.childElementCount, list.childElementCount + ROWS_AT_ONCE).map(render));
    const left = items.length - list.childElementCount;
    button.hidden = !left;
    button.textContent = t("mShowMore", { count: formatNumber(Math.min(left, ROWS_AT_ONCE)), left: formatNumber(left) });
  };
  button.addEventListener("click", () => {
    more();
    if (button.hidden) list.focus({ preventScroll: true });
  });
  more();
  return [list, button];
}

/** A list that can be opened, filled when it is. ``open`` is asked and told about it: [get(), set(open)]. */
function folding(summary, content, [isOpen, setOpen], focusKey, cls = "") {
  const body = el("div", { class: "m-run-body" });
  const details = el("details", { class: `m-over-target ${cls}`, open: isOpen() }, el("summary", { "data-focus": focusKey }, summary), body);
  const fillBody = () => {
    if (details.open && !body.childElementCount) fill(body, content());
  };
  details.addEventListener("toggle", () => {
    if (details.open !== isOpen()) setOpen(details.open);
    fillBody();
  });
  fillBody();
  return details;
}

/** Remembers what the user opened or closed; ``usual``: what it is without that. */
function openState(key, usual) {
  return [() => s.open.get(key) ?? usual, (open) => s.open.set(key, open)];
}

function byTarget(items) {
  const groups = new Map();
  for (const item of items) {
    if (!groups.has(item.target)) groups.set(item.target, []);
    groups.get(item.target).push(item);
  }
  return [...groups].sort(([a], [b]) => a.localeCompare(b, getLang(), { numeric: true }));
}

function card(title, cls, ...children) {
  return el("section", { class: `panel m-card ${cls}` }, el("h2", { tabindex: "-1" }, title), children);
}

// ------------------------------------------------------------------ the page
/**
 * The DOM of step 3, hidden. ``given``: { thumb(entry), marks(entry), isOffline(entry), source(id), collectHref(),
 * drives(), loadDrives(), watchOverflow(node) } of media.js, and ``badge``, the element in the bar of steps that tells about a run.
 */
export function buildTransfer(given) {
  if (dom && !dom.root.isConnected) showTransfer(false); // left for another area; switching the language is no reason to forget
  host = given;
  const live = el("p", { class: "sr-only", role: "status" });
  const offline = el("p", { class: "m-run-alert", role: "alert", hidden: true });
  const body = el("div", { class: "m-run-view" });
  dom = { root: el("div", { class: "m-run", hidden: true }, live, offline, body), live, offline, body, view: null, update: null };
  clearTimeout(timer);
  timer = setTimeout(poll); // when it is part of the page
  return dom.root;
}

/** Step 3 is opened or left. */
export function showTransfer(visible) {
  const opened = visible && !s.visible;
  if (!visible && s.visible) {
    // nothing dangerous or half decided waits for the user to come back
    forgetChoices();
    dom.view = null;
  }
  s.visible = visible;
  dom.root.hidden = !visible;
  if (visible) render();
  if (!opened) return;
  host.loadDrives().then(render);
  refreshCheck();
  kick();
}

/** The basket changed, here or in another tab. */
export function planChanged() {
  s.check = null;
  s.reviewed = false;
  if (!s.visible) return;
  if (dom.view === "plan") dom.renderPlan();
  render();
  refreshCheck();
}

/** A source was plugged in or out. */
export function sourcesChanged() {
  if (!s.visible) return;
  if (dom.view === "plan") dom.renderPlan();
  refreshCheck();
}

/** A target folder has another name; ``path(old)`` gives the new one. */
export function targetRenamed(path) {
  s.open = new Map([...s.open].map(([key, open]) => [key.startsWith("plan ") ? `plan ${path(key.slice(5))}` : key, open]));
}

/** What is going on, see VIEWS. */
function currentStage() {
  if (s.lost) return "lost";
  if (s.run === undefined) return "loading";
  if (!s.run) return "plan";
  if (!isOver(s.run)) return "run";
  if (isDeleting(s.run)) return "delete";
  return recall(s.run.id).closed ? "plan" : "result";
}

/** The same for step 3, which needs all files to show a result. */
function currentView() {
  const stage = currentStage();
  return stage === "result" && s.files.size < s.run.files ? "loading" : stage;
}

const VIEWS = { loading: buildLoading, lost: buildLost, plan: buildPlan, run: buildProgress, delete: buildProgress, result: buildResult };

function render() {
  if (!dom?.root.isConnected) return;
  const view = currentView();
  renderBadge(currentStage());
  dom.offline.hidden = !s.offline;
  if (s.offline) setText(dom.offline, t(view === "run" || view === "delete" ? "mConnectionLostRun" : "mConnectionLost"));
  if (!s.visible) return;
  const key = ["run", "delete", "result"].includes(view) ? `${view} ${s.run.id}` : view;
  if (dom.view !== key) {
    const focused = dom.body.contains(document.activeElement);
    const before = dom.view;
    dom.view = key;
    dom.update = dom.changed = dom.syncDelete = null;
    const { nodes, update, title } = VIEWS[view]();
    dom.body.replaceChildren(...nodes);
    dom.update = update;
    if (focused) title.focus();
    if (before && before !== "loading") announce(view);
    if (view === "plan") refreshCheck();
  }
  dom.update?.();
}

/** Only the big steps are read out. */
function announce(view) {
  const text = { run: "mSayStarted", delete: "mSayDeleting", result: "mSayOver" }[view];
  dom.live.textContent = text ? t(text) : "";
}

function renderBadge(stage) {
  const { badge } = host;
  const run = s.run;
  let text = "";
  if (stage === "run") text = t("mBadgeRunning", { percent: formatPercent(Math.floor(runPercent(run))) });
  if (stage === "delete") text = t("mBadgeDeleting", { done: formatNumber(handled(run.deletion)), total: formatNumber(run.deletion.files) });
  if (stage === "result") text = t("mBadgeOver");
  if (stage === "lost") text = "!";
  const busy = stage === "run" || stage === "delete";
  if (busy && s.offline) text = t("mBadgeOffline");
  badge.hidden = !text;
  badge.classList.toggle("busy", busy && !s.offline);
  setText(badge, text);
}

function heading(text) {
  return el("h1", { tabindex: "-1" }, text);
}

function columns(left, right, cls = "") {
  return [el("div", { class: `m-run-cols ${cls}` }, left, host.watchOverflow(right))];
}

function buildLoading() {
  const title = el("p", { class: "loading", tabindex: "-1" }, t("loading"));
  return { nodes: [title], title };
}

function logLink(id) {
  return el("a", { class: "btn", href: `${RUNS}/${id}/log`, target: "_blank", rel: "noopener", "data-focus": "log" }, icon("reveal"), t("mOpenLog"));
}

/** The app was started again: nothing is known about the run but its log. */
function buildLost() {
  const { id, over } = s.lost;
  const title = heading(t("mLostTitle"));
  const back = el("button", { class: "btn primary", type: "button", onclick: () => {
    remember(id, { over: true, closed: true });
    s.lost = null;
    basket.load();
    render();
  } }, t("mToPlan"));
  return {
    nodes: [el("section", { class: "panel m-card m-run-lost" }, title, el("p", {}, t(over ? "mLostOver" : "mLostRunning")), el("p", {}, t("mRepeatHint")),
      el("div", { class: "actions" }, back, logLink(id)))],
    title,
  };
}

// ------------------------------------------------------------------ the plan
/** Every run starts with "Kopieren" and has to be looked at. */
function forgetChoices() {
  s.mode = "copy";
  s.reviewed = false;
  s.startError = null;
}

function buildPlan() {
  const title = heading("");
  const planBox = el("div", {});
  const left = el("section", { class: "panel m-over", "aria-label": t("mOverTitle") }, title, planBox);

  // what happens to the originals
  const modes = ["copy", "move"].map((mode) => {
    const radio = el("input", { type: "radio", name: "m-run-mode", value: mode, id: `m-mode-${mode}`, "data-focus": `mode-${mode}` });
    radio.addEventListener("change", () => {
      forgetChoices();
      s.mode = mode;
      render();
    });
    const label = el("label", { class: "m-mode", for: `m-mode-${mode}` }, radio,
      el("span", {}, el("strong", {}, t(mode === "copy" ? "mModeCopy" : "mModeMove")), " – ", t(mode === "copy" ? "mModeCopyText" : "mModeMoveText")));
    return { mode, radio, label };
  });
  const modeCard = el("fieldset", { class: "panel m-card m-modes" }, el("legend", {}, t("mModeTitle")), modes.map((m) => m.label));

  // start
  const facts = el("p", { class: "m-run-facts" });
  const blocked = el("div", { class: "m-run-blocked", id: "m-run-blocked" });
  const reviewed = el("input", { type: "checkbox", id: "m-run-reviewed" });
  reviewed.addEventListener("change", () => {
    s.reviewed = reviewed.checked;
    s.startError = null;
    render();
  });
  const start = el("button", { class: "btn primary m-run-main", type: "button", "aria-describedby": "m-run-blocked m-run-why-off", onclick: startRun });
  const why = el("p", { class: "hint", id: "m-run-why-off" }); // the only reason left once nothing is blocked
  const last = el("button", { class: "btn small", type: "button", hidden: true, onclick: () => {
    remember(s.run.id, { closed: false });
    s.previewFor = "";
    render();
    kick();
  } }, t("mLastResult"));
  const back = el("a", { class: "btn" });
  const startCard = card(t("mStep1"), "", facts, blocked,
    el("label", { class: "m-run-check", for: "m-run-reviewed" }, reviewed, t("mReviewed")), start, why, back, last);

  dom.renderPlan = () => keepFocus(left, () => {
    const all = basket.list();
    title.textContent = t("mOverSum", { files: filesText(all.filter((item) => item.target)) });
    fill(planBox, planContent(all));
  });
  dom.renderPlan();

  const update = () => {
    const problems = startProblems();
    const ready = s.check?.ready && s.check.files > 0;
    for (const m of modes) {
      m.radio.checked = s.mode === m.mode;
      m.label.classList.toggle("chosen", s.mode === m.mode);
    }
    facts.textContent = ready ? t("mStartFacts", { files: filesSum(s.check.files, s.check.bytes) }) : "";
    facts.hidden = !ready;
    const key = JSON.stringify([problems, Boolean(s.check)]);
    if (blocked.dataset.key !== key) {
      blocked.dataset.key = key;
      fill(blocked, problems.map((text) => el("p", { class: "warning", role: "alert" }, text)),
        !problems.length && !s.check ? el("p", { class: "loading" }, t("mChecking")) : null);
    }
    reviewed.checked = s.reviewed;
    reviewed.disabled = !ready;
    start.disabled = !ready || !s.reviewed;
    why.hidden = !ready;
    setText(why, s.reviewed ? " " : t("mStartNotReviewed")); // the buttons below do not move
    start.textContent = t(s.starting ? "mStarting" : s.mode === "move" ? "mStartMove" : "mStartCopy");
    const filled = basket.count > 0;
    back.href = filled ? "#/media/distribute" : host.collectHref();
    back.textContent = t(filled ? "mBackToDistribute" : "mBackToCollect");
    last.hidden = !s.run;
    dom.renderSpace();
  };
  return { nodes: columns(left, el("aside", { class: "m-run-side", "aria-label": t("mRunSide") }, modeCard, startCard), "planning"), update, title };
}

function planContent(all) {
  const planned = all.filter((item) => item.target);
  const open = all.filter((item) => !item.target);
  const skipped = el("div", {});
  const space = el("div", {});
  dom.renderSpace = () => {
    const key = JSON.stringify([s.check, s.mode, host.drives().map((d) => d.label)]);
    if (space.dataset.key === key) return;
    space.dataset.key = key;
    fill(skipped, skippedNote(planned));
    fill(space, spaceTable());
  };
  return [
    el("p", { class: "intro" }, t(all.length ? "mOverIntro" : "mDistBasketEmpty")),
    open.length ? el("p", { class: "warning", role: "note" },
      t(open.length === 1 ? "mOverNoTargetOne" : "mOverNoTarget", { files: filesText(open) }), " ",
      el("a", { href: "#/media/distribute", "data-focus": "over-open" }, t("mBackToDistribute"))) : null,
    skipped,
    planned.length ? el("h2", {}, t("mOverTargets")) : all.length ? el("p", { class: "m-basket-empty" }, t("mOverEmpty")) : null,
    ...byTarget(planned).map(([target, items]) => folding(
      [icon("dir", "icon kind-dir"), el("span", { class: "m-over-path" }, target), el("span", { class: "m-over-sum" }, filesText(items))],
      () => longList(items, (item) => el(
        "li",
        { class: "m-pick done" },
        el("span", { class: "m-thumb small" }, host.thumb(item)),
        el("span", { class: "m-basket-text" },
          el("span", { class: "m-name", title: item.name }, item.name),
          el("small", { title: `${item.sourceName} › ${item.path}` }, `${item.sourceName} › ${item.path}`),
          host.marks(item)),
        el("span", { class: "m-size" }, formatSize(item.size)),
      ), "m-over-files"),
      openState(`plan ${target}`, planned.length <= OPEN_UP_TO),
      `over-${target}`,
    )),
    space,
  ];
}

/** Files of the plan that this run would leave out, as the server counts them. */
function skippedNote(planned) {
  const skipped = Object.entries(s.check?.skipped ?? {});
  if (!skipped.length) return null;
  const count = skipped.reduce((sum, [, n]) => sum + n, 0);
  const gone = [...new Set(planned.filter(host.isOffline).map((item) => item.sourceName))].join(", ");
  return el("div", { class: "warning", role: "note" },
    el("p", {}, t(count === 1 ? "mSkippedBeforeOne" : "mSkippedBefore", { count: formatNumber(count) })),
    el("ul", {}, skipped.map(([reason, n]) => el("li", {},
      formatNumber(n), reason === "source_disconnected" && gone ? ` (${gone})` : null, `: ${codeText(COPY_REASONS, reason)}`))));
}

/** Free space before and after, with the numbers that decide whether the server starts. */
function spaceTable() {
  const drives = s.check?.drives ?? [];
  if (!drives.length) return [];
  const compared = s.check.files - drives.reduce((sum, d) => sum + d.files, 0);
  return [
    el("h2", {}, t("mOverSpace")),
    el("div", { class: "m-table-wrap" }, el(
      "table",
      { class: "m-table" },
      el("thead", {}, el("tr", {},
        el("th", { scope: "col" }, t("mOverDrive")),
        ["mOverNeeded", "mOverBefore", "mOverAfter"].map((key) => el("th", { scope: "col", class: "num" }, t(key))))),
      el("tbody", {}, drives.map((d) => el(
        "tr",
        {},
        el("th", { scope: "row" }, driveName(d.drive)),
        el("td", { class: "num" }, formatSize(d.needed)),
        el("td", { class: "num" }, formatSize(d.free)),
        el("td", { class: `num${d.enough ? "" : " m-negative"}` }, d.enough ? formatSize(d.free - d.needed) : `−${formatSize(d.needed - d.free)}`),
      ))),
    )),
    compared > 0 ? el("p", { class: "hint" }, t(compared === 1 ? "mOverComparedOne" : "mOverCompared", { count: formatNumber(compared) })) : null,
    s.mode === "move" ? el("p", { class: "hint" }, t("mOverMoveSpace")) : null,
  ];
}

function driveName(path) {
  const drive = host.drives().find((d) => d.path.toLowerCase() === path.toLowerCase());
  return drive?.label ? `${drive.label} (${path.slice(0, 2)})` : path;
}

/** Why the run cannot start, as sentences. */
function startProblems() {
  const error = s.startError ?? s.checkError ?? s.check?.error;
  if (!error) return s.check && !s.check.files ? [t("mStartAllSkipped")] : [];
  if (error.code === "insufficient_space" && error.drives?.length) {
    return error.drives.map((d) => t("mStartNoSpace", {
      drive: driveName(d.drive), needed: formatSize(d.needed), free: formatSize(d.free), missing: formatSize(d.needed - d.free),
    }));
  }
  if (error.code === "changed") return [t("mStartChanged")];
  const key = textKey(START_ERRORS, error.code);
  return [key && error.code !== "insufficient_space" ? t(key, { target: error.target ?? "" }) : t("error", { message: error.message })];
}

const problemOf = (err) => ({ ...err.info, code: err.code, message: err.message });

/** Asks the server what a run would do now, after everything is stored. */
async function refreshCheck() {
  if (!s.visible || !["plan", "loading"].includes(currentView())) return;
  const seq = ++s.checkSeq;
  let check = null;
  let error = null;
  try {
    if (!(await basket.save())) throw new ApiError("", 0, "basket_not_saved");
    if (seq !== s.checkSeq) return;
    check = await api("GET", `${RUNS}/check`);
  } catch (err) {
    error = problemOf(err);
  }
  if (seq !== s.checkSeq) return;
  const key = (c) => c && JSON.stringify([c.files, c.bytes, c.skipped, c.without_target]);
  if (s.check && key(check) !== key(s.check)) s.reviewed = false; // other files than the ones that were looked at
  s.check = check;
  s.checkError = error;
  render();
}

async function startRun() {
  if (s.starting || !s.reviewed) return; // not disabled meanwhile: the button would lose the focus
  const { mode } = s;
  const unchanged = () => s.reviewed && s.mode === mode && s.visible;
  s.starting = true;
  s.startError = null;
  render();
  try {
    if (!(await basket.save())) throw new ApiError("", 0, "basket_not_saved");
    await basket.load(); // another tab may have changed what the server would copy now
    if (!unchanged()) throw new ApiError("", 0, "changed");
    const { run } = await api("POST", RUNS, { mode });
    forgetChoices();
    s.check = null;
    accept(run);
  } catch (err) {
    s.reviewed = false;
    s.startError = problemOf(err);
    if (err.code !== "changed") refreshCheck();
  }
  s.starting = false;
  kick();
  render();
}

// ------------------------------------------------------------------ what the server says about the run
function accept(run) {
  const id = run?.id ?? null;
  const before = s.run;
  if (id !== (before?.id ?? null) || before === undefined) {
    const known = before ?? remembered();
    const note = recall(known.id);
    const missed = known.id && !note.closed && (before || !note.over);
    s.lost = !run && missed ? { id: known.id, over: Boolean(note.over) } : null;
    Object.assign(s, {
      files: new Map(), revision: 0, time: new RemainingTime(), startError: null, preview: null, previewError: null, previewFor: "", deleteError: null,
    });
  }
  s.run = run;
  if (!run) return;
  remember(id, { over: isOver(run) && !isDeleting(run) });
  if (!isOver(run)) s.time.add(performance.now() / 1000, run);
  if (isDeleting(run)) s.preview = null; // the list is another one afterwards
}

/** The files that changed since the last time. */
async function syncFiles(seq) {
  for (let more = true; more;) {
    const answer = await api("GET", `${RUNS}/current/files?since=${s.revision}&limit=${FILES_AT_ONCE}`, undefined, { signal: AbortSignal.timeout(TIMEOUT_MS) });
    if (seq !== pollSeq || answer.run !== s.run?.id) return; // another run: the next poll starts from the beginning
    for (const file of answer.files) {
      s.files.set(file.nr, file);
      dom.changed?.add(file.nr);
    }
    s.revision = answer.revision;
    more = answer.more;
  }
}

/** What would be deleted, asked again whenever something changed. */
async function syncPreview(seq) {
  if (!asksAboutOriginals()) return;
  const key = `${s.run.id} ${s.run.revision}`;
  if (s.previewFor === key) return;
  try {
    const preview = await api("GET", `${RUNS}/${s.run.id}/delete`, undefined, { signal: AbortSignal.timeout(TIMEOUT_MS) });
    if (seq !== pollSeq || s.deleting) return;
    s.preview = preview;
    s.previewError = null;
  } catch (err) {
    if (err.code === "offline") throw err;
    if (seq !== pollSeq) return;
    s.preview = null;
    s.previewError = err.code ?? err.message;
  }
  s.previewFor = key;
}

/** Step 2 is for runs that moved and got to their end, until the user decided or something went badly wrong. */
function asksAboutOriginals() {
  const run = s.run;
  return Boolean(run) && run.mode === "move" && run.state === "done" && !isDeleting(run) && !run.deletion?.error && !recall(run.id).kept;
}

function kick() {
  clearTimeout(timer);
  poll();
}

async function poll() {
  const me = dom;
  if (!me?.root.isConnected) return;
  clearTimeout(timer);
  const seq = ++pollSeq;
  try {
    const { run } = await api("GET", `${RUNS}/current`, undefined, { signal: AbortSignal.timeout(TIMEOUT_MS) });
    if (seq !== pollSeq || me !== dom) return;
    accept(run);
    if (run && s.visible && currentView() !== "plan") {
      await syncFiles(seq);
      if (seq === pollSeq) await syncPreview(seq);
    }
    if (seq !== pollSeq || me !== dom) return;
    if (s.offline) refreshCheck();
    s.offline = false;
  } catch {
    if (seq !== pollSeq || me !== dom) return;
    s.offline = true; // nothing is known: what was shown stays, and is not taken for finished
  }
  const busy = s.run && (!isOver(s.run) || isDeleting(s.run));
  timer = setTimeout(poll, s.offline ? POLL_MS.offline : !busy ? POLL_IDLE_MS : s.visible ? POLL_MS.shown : POLL_MS.elsewhere);
  render();
}

/** The window is looked at again: other programs and tabs may have changed something. */
function lookAgain() {
  if (document.visibilityState !== "visible" || !dom?.root.isConnected) return;
  s.previewFor = "";
  kick();
  refreshCheck();
}
window.addEventListener("focus", lookAgain);
document.addEventListener("visibilitychange", lookAgain);

// ------------------------------------------------------------------ progress of copying and of deleting
const handled = (deletion) => deletion.files_done + deletion.counts.checking; // the phone is asked about the latter at the end

function statusText(file, current) {
  if (file.original) {
    const text = codeText(ORIGINALS, file.original);
    return file.original_reason ? `${text} ${codeText(ORIGINAL_REASONS, file.original_reason, file.original_detail)}` : text;
  }
  if (current?.nr === file.nr) return phaseText(current);
  const text = codeText(STATUSES, file.status);
  if (!file.reason) return text;
  return isSaved(file)
    ? `${text} ${t("mOriginalStays", { reason: codeText(ORIGINAL_REASONS, file.reason) })}`
    : `${text} ${codeText(COPY_REASONS, file.reason, file.detail)}`;
}

function phaseText(current) {
  const key = textKey(PHASES, current.phase);
  return key ? t(key, { percent: formatPercent(Math.floor(100 * phasePart(current))) }) : t("mFileRunning");
}

const BAD = ["failed", "skipped", "not_processed", "unconfirmed", "still_there", "deleted_permanently"];

function rowLevel(file) {
  if (BAD.includes(file.original ?? file.status) || (file.original === "kept" && file.original_reason !== "cancelled")) return "bad";
  return ["waiting", "running", "deleting", "checking"].includes(file.original ?? file.status) ? "open" : "good";
}

function buildProgress() {
  const deleting = isDeleting(s.run);
  const move = s.run.mode === "move";
  const title = heading(t(deleting ? "mDeletingTitle" : "mRunningTitle"));
  const listBox = el("div", {});
  const left = el("section", { class: "panel m-over", "aria-label": t("mRunFiles") }, el("h2", {}, t("mRunFiles")),
    el("p", { class: "intro" }, t(deleting ? "mDeletingIntro" : "mRunningIntro")), listBox);

  const total = bar();
  total.node.removeAttribute("aria-hidden");
  for (const [name, value] of [["role", "progressbar"], ["aria-valuemin", "0"], ["aria-valuemax", "100"], ["aria-label", t("mRunTotal")]]) total.node.setAttribute(name, value);
  const totalText = el("p", { class: "m-run-total" });
  const leftText = el("p", { class: "m-run-left" });
  const counts = el("p", { class: "m-run-counts" });
  const current = { box: el("div", { class: "m-run-current" }), name: el("strong", {}), place: el("small", {}), bar: bar(), text: el("span", {}) };
  current.box.append(current.name, current.place, ...(deleting ? [] : [current.bar.node]), current.text);
  // "Abbrechen" stays where it is: a second click must not hit "Sofort abbrechen"
  const cancel = el("button", { class: "btn", type: "button", onclick: () => cancelRun(false) });
  const cancelNow = el("button", { class: "btn", type: "button", "aria-describedby": "m-cancel-now", onclick: () => cancelRun(true) }, t("mCancelNow"));
  const nowHint = el("p", { class: "hint", id: "m-cancel-now" }, t("mCancelNowHint"));
  const nowBox = el("div", { class: "m-run-now", hidden: true }, cancelNow, nowHint);
  const cancelHint = el("p", { class: "hint", role: "status" });
  const side = el("aside", { class: "m-run-side", "aria-label": t("mRunSide") }, el("section", { class: "panel m-card" }, title,
    total.node, totalText, leftText, current.box, counts, cancel, cancelHint, nowBox,
    el("p", { class: "hint" }, t(deleting ? "mDeletingHint" : move ? "mRunningHintMove" : "mRunningHint"))));

  // the files: rows are made once and then only changed
  const rows = new Map(); // number -> { file, fill, text, node } of those that were shown so far
  let groups = []; // [files, sum]
  let shown = -1; // number of files in the list
  let marked = null; // number of the file that was the current one
  dom.changed = new Set();
  const filesShown = () => [...s.files.values()].filter((file) => !deleting || file.original);

  const syncRow = (nr) => {
    const row = rows.get(nr);
    if (!row) return;
    const file = s.files.get(nr);
    const now = !deleting && s.run.current?.nr === nr ? s.run.current : null;
    const level = now ? "open" : rowLevel(file);
    const percent = now ? Math.max(row.percent, filePercent(now, file, s.run.mode)) : level === "open" ? (file.original === "checking" ? 50 : 0) : 100;
    row.percent = now ? percent : 0;
    row.fill.style.width = `${percent}%`;
    row.node.dataset.level = level;
    setText(row.text, statusText(file, now));
  };
  const makeRow = (file) => {
    const progress = bar();
    const text = el("span", { class: "m-run-status" });
    const node = el("li", { class: "m-run-file" },
      el("span", { class: "m-basket-text" },
        el("span", { class: "m-name", title: file.name }, file.name),
        el("small", { title: `${file.source_name} › ${file.path}` }, `${file.source_name} › ${file.path}`)),
      el("span", { class: "m-size" }, formatSize(file.size)),
      el("span", { class: "m-run-progress" }, progress.node, text));
    rows.set(file.nr, { fill: progress.fill, text, node, percent: 0 });
    syncRow(file.nr);
    return node;
  };
  const makeList = () => {
    const files = filesShown().sort((a, b) => a.nr - b.nr);
    shown = files.length;
    rows.clear();
    groups = [];
    keepFocus(left, () => fill(listBox, byTarget(files).map(([target, items]) => {
      const sum = el("span", { class: "m-over-sum" });
      groups.push([items.map((file) => file.nr), sum]);
      return folding([icon("dir", "icon kind-dir"), el("span", { class: "m-over-path" }, target), sum], () => longList(items, makeRow),
        openState(`run ${target}`, files.length <= OPEN_UP_TO), `run-${target}`);
    })));
  };
  const syncSums = () => {
    for (const [numbers, sum] of groups) {
      const levels = numbers.map((nr) => rowLevel(s.files.get(nr)));
      const bad = levels.filter((level) => level === "bad").length;
      const done = levels.filter((level) => level !== "open").length;
      setText(sum, t("mGroupDone", { done: formatNumber(done), total: formatNumber(numbers.length) })
        + (bad ? ` · ${t(bad === 1 ? "mProblemsOne" : "mProblems", { count: formatNumber(bad) })}` : ""));
    }
  };

  const update = () => {
    const run = s.run;
    const job = deleting ? run.deletion : run;
    const percent = deleting ? (100 * handled(job)) / Math.max(1, job.files) : runPercent(run);
    total.fill.style.width = `${percent}%`;
    total.node.setAttribute("aria-valuenow", String(Math.floor(percent)));
    setText(totalText, deleting
      ? t("mDeletingTotal", { done: formatNumber(handled(job)), total: formatNumber(job.files) }, { total: job.files })
      : t("mRunningTotal", { done: formatNumber(run.files_done), total: formatNumber(run.files), percent: formatPercent(Math.floor(percent)) }, { total: run.files }));

    const silent = deleting || s.offline || job.cancelling;
    const seconds = silent ? null : s.time.seconds(run);
    setText(leftText, seconds != null ? remainingText(seconds) : silent ? "\u00a0" : t("mLeftUnknown")); // the buttons below do not move
    leftText.hidden = deleting;

    const now = job.current;
    current.box.hidden = !now && job.phase !== "checking";
    setText(current.name, now?.name ?? "");
    setText(current.place, now ? `${now.source_name} › ${now.path}${deleting ? "" : ` → ${now.target}`}` : "");
    setText(current.text, deleting ? t(now ? "mOrigDeleting" : "mDeletingChecking") : now ? phaseText(now) : "");
    if (now && !deleting) {
      const before = current.nr === now.nr ? current.percent : 0;
      current.nr = now.nr;
      current.percent = Math.max(before, filePercent(now, s.files.get(now.nr), run.mode));
      current.bar.fill.style.width = `${current.percent}%`;
    }

    const parts = Object.entries(deleting ? { deleted: "mCountDeleted", recycled: "mCountRecycled", unconfirmed: "mCountUnconfirmed", still_there: "mCountStillThere", kept: "mCountKept" }
      : { copied: "mCountCopied", already_saved: "mCountSaved", skipped: "mCountSkipped", failed: "mCountFailed" });
    setText(counts, parts.filter(([key]) => job.counts[key]).map(([key, text]) => t(text, { count: formatNumber(job.counts[key]) })).join(" · "));
    counts.hidden = !counts.textContent;

    cancel.setAttribute("aria-disabled", String(Boolean(job.cancelling)));
    setText(cancel, t(job.cancelling ? "mCancelAsked" : "mCancelRun"));
    setText(cancelHint, !job.cancelling ? t(deleting ? "mCancelDeleteHint" : "mCancelHint")
      : t(deleting ? "mCancellingDelete" : job.cancelling === "now" ? "mCancellingNow" : "mCancelling"));
    nowBox.hidden = deleting || job.cancelling !== "after_file";

    const grown = filesShown().length !== shown;
    if (grown) makeList();
    for (const nr of new Set([...dom.changed, marked, now?.nr])) syncRow(nr);
    marked = now?.nr;
    if (grown || dom.changed.size) syncSums();
    dom.changed.clear();
  };
  return { nodes: columns(left, side), update, title };
}

async function cancelRun(now) {
  const job = isDeleting(s.run) ? s.run.deletion : s.run;
  if (job.cancelling && !now) return;
  try {
    await api("DELETE", `${RUNS}/current${now ? "?now=true" : ""}`);
  } catch (err) {
    showToast(err.code === "offline" ? t("mConnectionLost") : t("error", { message: err.message }), true);
  }
  kick();
}

// ------------------------------------------------------------------ results and step 2
const GROUPS = {
  deleted_permanently: "mGroupPermanently", copy_lost: "mGroupCopyLost", unconfirmed: "mGroupUnconfirmed", still_there: "mGroupStillThere",
  failed: "mGroupFailed", skipped: "mGroupSkipped", stays: "mGroupStays", not_processed: "mGroupNotProcessed",
  deleted: "mGroupDeleted", recycled: "mGroupRecycled", kept: "mGroupKept", copied: "mGroupCopied", already_saved: "mGroupSaved",
};

/** Is there still something to decide? Also when nothing can be deleted, as long as nobody was asked. */
function isAsking() {
  if (!asksAboutOriginals() || s.previewError) return false;
  return !s.preview || s.preview.files > 0 || !s.run.deletion;
}

function buildResult() {
  const title = heading("");
  const resultBox = el("div", {});
  const left = el("section", { class: "panel m-over", "aria-label": t("mResult") }, title, resultBox);
  const side = el("aside", { class: "m-run-side", "aria-label": t("mRunSide") });
  let leftKey = null;
  let sideKey = null;

  const update = () => {
    const run = s.run;
    const asking = isAsking();
    const { kept } = recall(run.id);
    const refused = new Map((s.preview?.refused ?? []).map((f) => [f.nr, f.reason]));
    const files = [...s.files.values()].sort((a, b) => a.nr - b.nr);

    const nextLeft = JSON.stringify([run.revision, s.revision, asking, kept, [...refused]]);
    if (nextLeft !== leftKey) {
      leftKey = nextLeft;
      const found = resultGroups(run, files, { asking, kept, refused });
      title.textContent = t(resultTitle(run, asking, found));
      keepFocus(left, () => fill(resultBox, resultContent(run, files, found, asking, kept)));
    }

    // not the details of the list: the card with the field is only made again if the list is another one
    const done = finishedInBasket(run, files, kept).length;
    const nextSide = JSON.stringify([asking, asking && s.preview && previewKey(s.preview), asking ? null : done, s.deleteError, s.previewError, run.deletion?.started_at]);
    if (nextSide !== sideKey) {
      sideKey = nextSide;
      const focused = side.contains(document.activeElement);
      keepFocus(side, () => fill(side, asking ? questionCard(run, files) : doneCard(run, done)));
      if (focused && !side.contains(document.activeElement)) side.querySelector("h2").focus();
    }
    dom.syncDelete?.();
  };
  return { nodes: columns(left, side), update, title };
}

function resultTitle(run, asking, groups) {
  if (run.state === "cancelled") return "mResultCancelled";
  if (run.state !== "done" || run.deletion?.error) return "mResultError";
  if (asking) return run.deletion ? "mResultSomeLeft" : "mResultStep1";
  return groups.some((group) => group.problem) ? "mResultProblems" : "mResultDone";
}

function resultContent(run, files, groups, asking, kept) {
  const alert = (text) => el("p", { class: "m-run-alert" }, text);
  const note = (text) => el("p", { class: "warning", role: "note" }, text);
  const { deletion } = run;
  const refusing = files.some((file) => file.original_reason === "phone_refuses");
  const leftovers = files.filter((file) => file.leftover);
  const part = (wanted) => groups.filter((group) => group.problem === wanted).map((group) => resultGroup(group, files.length));
  const [problems, good] = [part(true), part(false)];
  return [
    run.state === "error" ? alert(codeText(RUN_ERRORS, run.error)) : null,
    run.mode === "move" && run.state !== "done" ? note(`${t(run.state === "cancelled" ? "mNotDeletedCancelled" : "mNotDeletedError")} ${t("mRepeatHint")}`) : null,
    run.mode === "copy" && run.state !== "done" ? note(t("mRepeatHint")) : null,
    deletion?.error ? alert(codeText(DELETION_ERRORS, deletion.error)) : null,
    deletion?.state === "cancelled" ? note(t("mDeletionCancelled")) : null,
    refusing ? alert(t("mPhoneRefuses")) : null,
    el("p", { class: "intro" }, t(run.mode === "copy" ? "mResultCopy" : asking ? "mResultAsking" : kept && !deletion ? "mResultKept" : "mResultMove",
      { time: formatTime(run.finished_at ?? run.started_at) })),
    problems.length ? [el("h2", {}, t("mResultBad")), problems].flat() : null,
    leftovers.length ? [
      el("h2", {}, t("mLeftoverTitle")),
      el("div", { class: "warning", role: "note" },
        longList(leftovers, (file) => el("li", {}, el("span", { class: "m-run-path" }, file.leftover),
          el("small", {}, t(/[\\/]\.ssw-[^\\/]*\.part$/.test(file.leftover) ? "mLeftoverPart" : "mLeftoverCopy"))), "m-run-plain")),
    ].flat() : null,
    el("h2", {}, t("mResultGood")),
    good.length ? good : el("p", { class: "m-basket-empty" }, t("mResultNothing")),
  ].flat();
}

function resultGroup(group, total) {
  const size = group.files.reduce((sum, { file }) => sum + file.size, 0);
  const title = Object.hasOwn(GROUPS, group.key) ? t(GROUPS[group.key]) : codeText({}, group.key);
  return folding(
    [el("span", { class: "m-over-path" }, title), el("span", { class: "m-over-sum" }, filesSum(group.files.length, size))],
    () => longList(group.files, ({ file, reason }) => resultRow(file, reason, group)),
    openState(`result ${s.run.id} ${group.key}`, group.problem || total <= OPEN_UP_TO),
    `result-${group.key}`,
    group.problem ? "bad" : "",
  );
}

function resultRow(file, reason, group) {
  const where = group.original && group.key === "recycled" ? null : file.copy ?? file.target;
  const why = reason ? codeText(group.original ? ORIGINAL_REASONS : COPY_REASONS, reason, group.original ? file.original_detail : file.detail) : null;
  return el("li", { class: "m-run-file result" },
    el("span", { class: "m-basket-text" },
      el("span", { class: "m-name", title: file.name }, file.name),
      el("small", { class: "m-run-path" }, `${file.source_name} › ${file.path}`),
      where && isSaved(file) ? el("small", { class: "m-run-path" }, `${t("mCopyAt")} ${where}`) : null,
      why ? el("span", { class: "m-run-why" }, why) : null,
      group.key === "copied" && file.detail.startsWith("date not kept") ? el("span", { class: "m-run-why" }, t("mDateNotKept")) : null),
    el("span", { class: "m-size" }, formatSize(file.size)));
}

/** Those that can leave the basket: still there, with the same target folder as in the run. */
function finishedInBasket(run, files, kept) {
  const entries = new Map(basket.list().map((entry) => [basketKey(entry.source, entry.path), entry]));
  return finishedFiles(run, files, kept).map((file) => [basketKey(file.source, file.path), file.target])
    .filter(([key, target]) => entries.get(key)?.target === target).map(([key]) => key);
}

async function removeFinished() {
  const run = s.run;
  await basket.load(); // another tab may have given them other targets
  if (run.id !== s.run?.id) return;
  const removed = basket.removeAll(finishedInBasket(run, [...s.files.values()], recall(run.id).kept));
  showToast(t(removed === 1 ? "mRemovedOne" : "mRemovedMany", { count: formatNumber(removed) }));
  render();
}

function doneCard(run, removable) {
  const error = s.previewError && !["delete_stopped", "unknown_run"].includes(s.previewError);
  return card(t("mWhatNow"), "",
    error && asksAboutOriginals() ? el("p", { class: "warning", role: "note" }, codeText(DELETE_ERRORS, s.previewError)) : null,
    removable ? el("button", { class: "btn primary m-run-main", type: "button", "data-focus": "remove", onclick: removeFinished }, t("mRemoveFinished")) : null,
    el("p", { class: "hint" }, t(removable ? (removable === 1 ? "mRemoveHintOne" : "mRemoveHint") : "mRemoveNone", { count: formatNumber(removable) })),
    logLink(run.id),
    el("button", { class: "btn", type: "button", "data-focus": "to-plan", onclick: () => {
      remember(run.id, { closed: true });
      render();
    } }, t("mToPlan")));
}

function placeName(source) {
  if (source.how === "permanent") return t("mDelPermanent");
  const path = host.source(source.source)?.path;
  return t("mDelRecycle", { drive: path ? path.slice(0, 1).toUpperCase() : source.name }); // the text adds the colon: "C: in den Papierkorb"
}

/** Step 2. Made again, with an empty field, whenever the list changes. */
function questionCard(run, files) {
  dom.syncDelete = null;
  const title = t("mStep2");
  if (!s.preview) return card(title, "danger", el("p", { class: "loading" }, t("loading")));
  const shown = s.preview;
  const phone = shown.sources.some((source) => source.how === "permanent");
  const pc = shown.sources.some((source) => source.how !== "permanent");
  const staying = [
    ...shown.refused.map((f) => ({ ...f, why: codeText(ORIGINAL_REASONS, f.reason, f.detail) })),
    ...files.filter((file) => !isSaved(file)).map((file) => ({ ...file, why: codeText(COPY_REASONS, file.reason, file.detail) })),
  ];
  const keep = el("button", { class: "btn", type: "button", "data-focus": "keep", onclick: () => {
    remember(run.id, { kept: true }); // the card disappears, and with it a request that was only being prepared
    s.deleteError = null;
    render();
  } }, t("mKeepOriginals"));
  const list = staying.length ? folding(
    el("span", { class: "m-over-path" }, t(staying.length === 1 ? "mDelStayingOne" : "mDelStaying", { count: formatNumber(staying.length) })),
    () => longList(staying, (f) => el("li", {}, el("strong", {}, f.name), el("small", { class: "m-run-path" }, `${f.source_name} › ${f.path}`), el("span", {}, f.why)), "m-run-plain"),
    openState(`staying ${run.id}`, staying.length <= 3),
    "staying",
  ) : null;
  const error = s.deleteError ? el("p", { class: "warning", role: "alert" }, s.deleteError) : null;
  if (!shown.files) return card(title, "", error, el("p", {}, t("mDelNothing")), list, keep, logLink(run.id));

  const input = el("input", {
    class: "input", type: "text", id: "m-del-word", autocomplete: "off", autocorrect: "off", autocapitalize: "off", spellcheck: "false", "data-focus": "word",
  });
  const button = el("button", { class: "btn danger", type: "button", onclick: () => deleteOriginals(run, shown, input) });
  dom.syncDelete = () => {
    button.disabled = !isConfirmed(input.value);
    button.textContent = s.deleting ? t("mDelStarting") : t(shown.files === 1 ? "mDelButtonOne" : "mDelButton", { count: formatNumber(shown.files) });
  };
  input.addEventListener("input", dom.syncDelete); // Enter does nothing: there is no form, and the button has to be meant
  return card(title, "danger",
    error,
    el("p", {}, t(shown.files === 1 ? "mDelIntroOne" : "mDelIntro", { originals: originalsSum(shown.files, shown.bytes) })),
    el("ul", { class: "m-del-sources" }, shown.sources.map((source) => el("li", { class: source.how === "permanent" ? "permanent" : "" },
      el("strong", {}, placeName(source)), el("span", {}, `${source.name} · ${originalsSum(source.files, source.bytes)}`)))),
    phone ? el("p", { class: "m-run-alert" }, t("mDelWarning")) : null,
    pc ? el("p", { class: "hint" }, t("mDelBinHint")) : null,
    list,
    el("label", { class: "m-del-label", for: "m-del-word" }, t("mDelWord")),
    input,
    el("div", { class: "m-del-buttons" }, button, keep),
    logLink(run.id));
}

/** Sends what stands in the field, for exactly the originals that are shown. */
async function deleteOriginals(run, shown, input) {
  if (s.deleting || !isConfirmed(input.value)) return; // the second click of a double click ends here
  s.deleting = true;
  dom.syncDelete?.();
  const url = `${RUNS}/${run.id}/delete`;
  try {
    const now = await api("GET", url);
    if (previewKey(now) !== previewKey(shown)) {
      s.preview = now;
      s.deleteError = t("mDelChanged");
    } else if (s.visible && input.isConnected && isConfirmed(input.value)) { // the card, and with it the field, is still this one
      const answer = await api("POST", url, { confirm: input.value, files: shown.sources.flatMap((source) => source.numbers) });
      s.deleteError = null;
      accept(answer.run);
    }
  } catch (err) {
    s.deleteError = codeText(DELETE_ERRORS, err.code, err.message);
    input.value = "";
  }
  s.deleting = false;
  s.previewFor = "";
  render();
  kick();
}
