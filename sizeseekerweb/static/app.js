import { formatDuration, formatNumber, formatPercent, formatSize, formatTime, getLang, setLang, t } from "./i18n.js";
import { squarify } from "./treemap.js";
import { POLL_IDLE_MS, SOURCES_EVERY, api, el, fill, icon, reveal, showCrumbs, showToast } from "./ui.js";
import { renderMedia } from "./media.js";

const view = document.getElementById("view");

const TREEMAP_MAX = 120;
const POLL_MS = 400;
const PHONES_MS = POLL_IDLE_MS * SOURCES_EVERY; // as often as the media area looks for sources

// UI state that survives navigation between folders.
const ui = { filter: "", sort: "size-desc", tab: "contents", query: "", searchKind: "all", dupQuery: "", dupKind: "all" };
const SEARCH_LIMIT = 200;
let renderToken = 0;

// ------------------------------------------------------------------ helpers
// el, icon, api, showCrumbs, showToast and reveal live in ui.js (shared with media.js).

/** Same thresholds as the original SizeSeeker: <=10 % green, >10 % blue, >=80 % red. */
function levelClass(percent) {
  if (percent == null) return "level-none";
  if (percent >= 80) return "level-high";
  if (percent > 10) return "level-mid";
  return "level-low";
}

function bar(percent, label, neutral = false) {
  const width = percent == null ? 0 : Math.max(percent, percent > 0 ? 0.6 : 0);
  return el(
    "span",
    { class: `bar ${neutral ? "level-neutral" : levelClass(percent)}`, role: "img", "aria-label": label ?? formatPercent(percent) },
    el("span", { class: "bar-fill", style: { width: `${Math.min(width, 100)}%` } }),
  );
}

function folderHref(path) {
  return `#/folder/${encodeURIComponent(path)}`;
}

function isInside(path, root) {
  const p = path.toLowerCase();
  const r = root.toLowerCase().replace(/[\\/]+$/, "");
  return p === r || p === `${r}\\` || p.startsWith(`${r}\\`) || p.startsWith(`${r}/`);
}

function setView(...children) {
  view.replaceChildren(...children.filter((child) => child != null && child !== false));
}

function message(text, ...actions) {
  return el("section", { class: "panel message" }, el("p", {}, text), actions.length ? el("div", { class: "actions" }, actions) : null);
}

// ------------------------------------------------------------------ breadcrumbs
function renderCrumbs(path) {
  let acc = "";
  showCrumbs(path.split("\\").filter(Boolean).map((part, index) => {
    acc = index === 0 ? `${part}\\` : `${acc}${index > 1 ? "\\" : ""}${part}`;
    return [part, folderHref(acc)];
  }));
}

// ------------------------------------------------------------------ drives
async function renderDrives(token) {
  document.title = "SizeSeekerWeb";
  setView(el("p", { class: "loading" }, t("loading")));
  let drives;
  try {
    drives = await api("GET", "/api/drives");
  } catch (err) {
    if (token === renderToken) setView(message(t("error", { message: err.message })));
    return;
  }
  if (token !== renderToken) return;
  const badges = new Map();
  const cards = drives.map((d) => {
    const badge = el("span", { class: "scanned-badge", hidden: true }, t("scannedBadge"));
    badges.set(d.path.toLowerCase(), badge);
    return driveCard(folderHref(d.path), "drive", d.path.replace(/\\$/, ""), d.label, driveSpace(d.used, d.free, d.total), badge);
  });
  const markScanned = (roots) => {
    const done = new Set(roots.map((r) => r.toLowerCase()));
    for (const [path, badge] of badges) badge.hidden = !done.has(path);
  };
  const list = el("ul", { class: "drives" }, cards);
  const none = drives.length ? null : message(t("noDrives"));
  setView(searchPanel(token), drivesHeader(token, markScanned), none ?? list);
  watchPhones(token, list, none); // asking a phone takes a moment or fails: the drives do not wait for it
}

let sourcesRequest = null; // the one going on; a page opened again meanwhile waits for it, too

/** Keeps the phones behind the drives up to date while the page is shown; everything else stays as it is. */
async function watchPhones(token, list, none) {
  const cards = new Map(); // source id -> { li, facts }
  let results = []; // the finished scans of phones (the server keeps them in memory)
  while (token === renderToken) {
    sourcesRequest ??= api("GET", "/api/media/sources").catch(() => null).finally(() => (sourcesRequest = null));
    const [sources, scans] = await Promise.all([sourcesRequest, api("GET", "/api/phone-scans").catch(() => null)]);
    if (token !== renderToken) return;
    results = scans ?? results; // no answer this time: what was known stays
    if (sources) showPhones(sources.filter((s) => s.type === "mtp" && s.connected), cards, list, none, results);
    await new Promise((resolve) => setTimeout(resolve, PHONES_MS));
  }
}

/**
 * The connected phones, and behind them those unplugged that have a scan result (in the order of the results).
 * A tile that is there keeps its place and its link when its phone is unplugged or plugged in again.
 */
function showPhones(phones, cards, list, none, results = []) {
  const shown = new Map(phones.map((p) => [p.id, p]));
  for (const r of results) {
    if (!shown.has(r.source)) shown.set(r.source, { id: r.source, name: r.root, connected: false, finished_at: r.finished_at });
  }
  for (const [id, { li }] of cards) {
    if (shown.has(id)) continue;
    if (li.contains(document.activeElement)) view.focus({ preventScroll: true });
    li.remove();
    cards.delete(id);
  }
  for (const phone of shown.values()) {
    const facts = JSON.stringify(phone.connected ? [phone.name, phone.free, phone.total] : ["offline", phone.name, phone.finished_at]);
    const known = cards.get(phone.id);
    if (known?.facts === facts) continue;
    const li = phone.connected ? phoneCard(phone) : offlinePhoneCard(phone);
    if (known) {
      known.li.firstChild.className = li.firstChild.className; // greyed or not
      known.li.firstChild.replaceChildren(...li.firstChild.childNodes); // the link stays, and the focus with it
      known.facts = facts;
    } else {
      list.append(li);
      cards.set(phone.id, { li, facts });
    }
  }
  if (!none) return;
  if (cards.size) none.replaceWith(list);
  else list.replaceWith(none);
}

function driveCard(href, iconName, name, label, ...details) {
  return el(
    "li",
    {},
    el(
      "a",
      { class: "drive", href },
      icon(iconName, "icon drive-icon"),
      el("span", { class: "drive-name" }, name, label ? el("small", {}, label) : null),
      ...details,
    ),
  );
}

function driveSpace(used, free, total) {
  const percent = total ? (used * 100) / total : 0;
  const usedText = t("used", { percent: formatPercent(percent) });
  return [
    bar(percent, usedText),
    el("span", { class: "drive-meta" }, t("free", { free: formatSize(free), total: formatSize(total) }), el("span", {}, usedText)),
  ];
}

/** Phones have no drive letter: they open in the analysis by their id, see phonePlace. Their name is in small letters, like that of a drive. */
function phoneCard({ id, name, free, total }) {
  const known = total && free != null; // not while the phone is locked
  return driveCard(phoneHref(id, ""), "phone", t("mTypePhone"), name, known ? driveSpace(total - free, free, total) : null);
}

/** A phone that is not plugged in, but was scanned: greyed like a source of the gallery, it opens the last result. */
function offlinePhoneCard({ id, name, finished_at: at }) {
  const li = driveCard(phoneHref(id, ""), "phone", t("mTypePhone"), name, el("span", { class: "drive-meta" }, t("phoneOfflineCard", { time: formatTime(at) })));
  li.firstChild.classList.add("offline");
  return li;
}

/** A folder of the scan of a phone: its path is relative to the phone ("" = the phone itself). */
function phoneHref(id, path) {
  return `#/phone/${encodeURIComponent(id)}/${encodeURIComponent(path)}`;
}

function drivesHeader(token, markScanned) {
  const button = el("button", { class: "btn primary", type: "button" }, icon("refresh"), t("scanAll"));
  const toggle = el("input", { type: "checkbox", id: "scan-on-start" });
  const status = el("div", { class: "index-line", hidden: true });
  const hint = el("p", { class: "intro" }, t("drivesIntro"));
  const runningText = el("span", { class: "index-text" });
  const cancel = el("button", { class: "btn", type: "button", onclick: () => api("DELETE", "/api/scans/all").catch(() => {}).then(refresh) }, t("cancel"));
  let wasRunning = false;
  let planned = null; // the next look while the scan runs
  let looks = 0;

  // One look at a time: "Abbrechen" looks at once, so the planned look goes, and the answer to an earlier look that is
  // still on its way no longer counts. With two looks the second one hid "abgebrochen" right after the first showed it.
  const refresh = async () => {
    clearTimeout(planned);
    const look = ++looks;
    let s;
    try {
      s = await api("GET", "/api/scans/all");
    } catch {
      return;
    }
    if (token !== renderToken || look !== looks) return;
    markScanned(s.scanned);
    const b = s.batch;
    const running = b && ["pending", "running"].includes(b.state);
    // "Alle scannen" is switched off while the scan runs and "Abbrechen" goes with its end: the focus goes along
    const focused = [button, cancel].includes(document.activeElement);
    button.disabled = Boolean(running);
    if (running) {
      wasRunning = true;
      const p = b.current?.progress;
      const elapsed = formatDuration(Date.now() / 1000 - (b.started_at ?? Date.now() / 1000));
      status.hidden = false;
      runningText.textContent = t("scanAllRunning", {
        drive: rootsText([b.roots[b.position]]), pos: b.position + 1, total: b.roots.length,
        dirs: formatNumber(p?.dirs ?? 0), size: formatSize(p?.bytes ?? 0), elapsed,
      }, { dirs: p?.dirs ?? 0 });
      // "Abbrechen" stays while the scan runs, and keeps the focus
      if (cancel.parentNode !== status) status.replaceChildren(el("span", { class: "mini-spinner", "aria-hidden": "true" }), runningText, cancel);
      if (focused) cancel.focus({ preventScroll: true });
      planned = setTimeout(refresh, 1000);
      return;
    }
    hint.textContent = t("scanAllHint", { drives: rootsText(s.roots) });
    if (wasRunning && b) {
      const text = b.state === "cancelled" ? t("scanAllCancelled") : t("scanAllDone", { drives: rootsText(b.roots) });
      status.hidden = false;
      status.replaceChildren(el("span", { class: "index-text", tabindex: "-1" }, text, b.failed.length ? ` ${t("scanAllFailed", { drives: rootsText(b.failed) })}` : ""));
    } else {
      status.hidden = true;
    }
    wasRunning = false;
    // the scan is over: its result gets the focus, not "Alle scannen", where one Enter more would start it again
    if (focused) status.querySelector(".index-text")?.focus({ preventScroll: true });
  };

  button.addEventListener("click", async () => {
    try {
      await api("POST", "/api/scans/all");
    } catch (err) {
      if (err.code !== "scan_running") showToast(t("error", { message: err.message }), true);
    }
    refresh();
  });
  toggle.addEventListener("change", async () => {
    try {
      await api("PUT", "/api/settings", { scan_on_start: toggle.checked });
      showToast(t("settingSaved"));
    } catch (err) {
      toggle.checked = !toggle.checked;
      showToast(t("error", { message: err.message }), true);
    }
  });
  api("GET", "/api/settings").then((s) => {
    if (token === renderToken) toggle.checked = s.scan_on_start;
  }).catch(() => {});
  refresh();

  return el(
    "section",
    { class: "drives-head" },
    el("div", { class: "drives-title" },
      el("h1", {}, t("drives")),
      el("div", { class: "drives-actions" },
        el("label", { class: "switch", for: "scan-on-start" }, toggle, el("span", {}, t("scanOnStart"))),
        button)),
    hint,
    status,
  );
}

// ------------------------------------------------------------------ search
function rootsText(roots) {
  return (roots || []).map((r) => r.replace(/\\$/, "")).join(", ");
}

function parentOf(path) {
  const cut = path.lastIndexOf("\\");
  const parent = path.slice(0, cut);
  return /^[A-Za-z]:$/.test(parent) ? `${parent}\\` : parent;
}

function searchPanel(token) {
  const input = el("input", {
    type: "search", class: "input search-input", placeholder: t("searchPlaceholder"), "aria-label": t("searchLabel"),
    value: ui.query, autocomplete: "off", spellcheck: "false",
  });
  const kind = el(
    "select",
    { class: "input", "aria-label": t("kindAll") },
    [["all", "kindAll"], ["dir", "kindDir"], ["file", "kindFile"]].map(([value, key]) => el("option", { value, selected: ui.searchKind === value }, t(key))),
  );
  const statusLine = el("div", { class: "index-line" });
  const note = el("p", { class: "index-note", hidden: true });
  const dupLine = el("div", { class: "dup-line", hidden: true });

  const refreshDuplicates = async () => {
    let d;
    try {
      d = await api("GET", "/api/duplicates?limit=1");
    } catch {
      return;
    }
    if (token !== renderToken) return;
    dupLine.hidden = d.state === "none";
    if (d.state === "analyzing") {
      dupLine.className = "dup-line";
      dupLine.replaceChildren(el("span", { class: "mini-spinner", "aria-hidden": "true" }), el("span", {}, t("dupAnalyzing", { percent: formatPercent(d.progress * 100) })));
      setTimeout(refreshDuplicates, 1500);
    } else if (d.state === "ready") {
      dupLine.className = d.total_groups ? "dup-line found" : "dup-line";
      fill(dupLine, // without duplicates there is no link, and no "null" in its place
        el("span", {}, d.total_groups
          ? t("dupFound", { wasted: formatSize(d.total_wasted), groups: formatNumber(d.total_groups) }, { groups: d.total_groups })
          : t("dupNone", { min: formatSize(d.min_size) })),
        d.total_groups ? el("a", { class: "btn", href: "#/duplicates" }, t("dupShow")) : null,
      );
    } else if (d.state === "error") {
      dupLine.className = "dup-line";
      dupLine.replaceChildren(el("span", {}, t("error", { message: d.error })));
    }
  };
  const info = el("p", { class: "result-info", "aria-live": "polite" });
  const results = el("ul", { class: "entries results", hidden: true });
  let indexed = false;
  let wasRunning = false;
  let seq = 0;
  let timer;
  let plannedStatus = null; // the next look while the index is built, one at a time as in drivesHeader
  let statusLooks = 0;
  const runningText = el("span", { class: "index-text" });
  const cancel = el("button", { class: "btn", type: "button", onclick: () => api("DELETE", "/api/index/build").catch(() => {}).then(refreshStatus) }, t("cancel"));

  const runSearch = async () => {
    const q = ui.query.trim();
    const mine = ++seq;
    if (!q) {
      info.textContent = "";
      results.hidden = true;
      return;
    }
    if (!indexed) {
      info.textContent = t("searchFirst");
      results.hidden = true;
      return;
    }
    try {
      const data = await api("GET", `/api/search?q=${encodeURIComponent(q)}&kind=${ui.searchKind}&limit=${SEARCH_LIMIT}`);
      if (mine !== seq || token !== renderToken) return;
      info.textContent = !data.results.length
        ? t("resultsNone")
        : data.more ? t("resultsMore", { count: formatNumber(data.results.length) }, { count: data.results.length }) : t("results", { count: formatNumber(data.results.length) }, { count: data.results.length });
      results.replaceChildren(...data.results.map(resultRow));
      results.hidden = !data.results.length;
    } catch (err) {
      if (mine !== seq || token !== renderToken) return;
      info.textContent = t("error", { message: err.message });
      results.hidden = true;
    }
  };

  const startIndex = async () => {
    try {
      await api("POST", "/api/index");
    } catch (err) {
      if (err.code !== "index_running") showToast(t("error", { message: err.message }), true);
    }
    refreshStatus();
  };

  const refreshStatus = async () => {
    clearTimeout(plannedStatus);
    const look = ++statusLooks;
    let s;
    try {
      s = await api("GET", "/api/index");
    } catch (err) {
      if (token === renderToken) statusLine.replaceChildren(el("span", {}, t("error", { message: err.message })));
      return;
    }
    if (token !== renderToken || look !== statusLooks) return;
    const hadIndex = indexed;
    indexed = Boolean(s.index);
    const b = s.build;
    note.hidden = true;
    // the focus stays in the line: from "Alles indexieren" or "Neu indexieren" to "Abbrechen", and to the text when that goes
    const focused = document.activeElement?.parentNode === statusLine;
    if (b && ["pending", "running"].includes(b.state)) {
      wasRunning = true;
      const elapsed = formatDuration(Date.now() / 1000 - (b.started_at ?? Date.now() / 1000));
      runningText.textContent = t("indexRunning", { roots: rootsText(b.roots), entries: formatNumber(b.progress.entries), dirs: formatNumber(b.progress.dirs), elapsed }, { entries: b.progress.entries, dirs: b.progress.dirs });
      // "Abbrechen" stays while the index is built, and keeps the focus
      if (cancel.parentNode !== statusLine) statusLine.replaceChildren(el("span", { class: "mini-spinner", "aria-hidden": "true" }), runningText, cancel);
      plannedStatus = setTimeout(refreshStatus, 1000);
    } else {
      const text = s.index
        ? t("indexInfo", { entries: formatNumber(s.index.entries), roots: rootsText(s.index.roots), time: formatTime(s.index.created_at) }, { entries: s.index.entries })
        : t("indexNone", { roots: rootsText(s.roots) });
      statusLine.replaceChildren(
        el("span", { class: "index-text", tabindex: "-1" }, text),
        el("button", { class: s.index ? "btn" : "btn primary", type: "button", onclick: startIndex }, icon("refresh"), t(s.index ? "indexAgain" : "indexStart")),
      );
      const notes = [];
      if (wasRunning && b?.state === "cancelled") notes.push(t("indexCancelled"));
      if (wasRunning && b?.state === "error") notes.push(t("indexFailed", { message: b.error }));
      if (s.index?.errors) notes.push(t("indexErrors", { count: formatNumber(s.index.errors) }, { count: s.index.errors }));
      note.textContent = notes.join(" ");
      note.hidden = !notes.length;
      if ((wasRunning && b?.state === "done") || indexed !== hadIndex) runSearch();
      wasRunning = false;
      if (indexed) refreshDuplicates();
    }
    // when the index is over, the text of the line gets the focus: on the button one Enter more would start it again
    if (focused) (cancel.parentNode === statusLine ? cancel : statusLine.firstChild).focus({ preventScroll: true });
  };

  input.addEventListener("input", () => {
    ui.query = input.value;
    clearTimeout(timer);
    timer = setTimeout(runSearch, 150);
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      clearTimeout(timer);
      runSearch();
    }
  });
  kind.addEventListener("change", () => {
    ui.searchKind = kind.value;
    runSearch();
  });
  refreshStatus();

  return el(
    "section",
    { class: "panel search-panel", "aria-labelledby": "search-title" },
    el("h2", { id: "search-title" }, t("searchTitle")),
    el("div", { class: "search-row" }, input, kind),
    el("p", { class: "hint" }, t("searchHint")),
    statusLine,
    note,
    dupLine,
    info,
    results,
  );
}

// ------------------------------------------------------------------ duplicates
const DUP_PAGE = 50;

async function renderDuplicates(token) {
  showCrumbs([[t("dupTitle")]]);
  document.title = `${t("dupTitle")} – SizeSeekerWeb`;
  const meta = el("p", { class: "meta" });
  const intro = el("p", { class: "intro" });
  const filter = el("input", { type: "search", class: "input", placeholder: t("dupFilter"), "aria-label": t("dupFilter"), value: ui.dupQuery ?? "" });
  const kind = el(
    "select",
    { class: "input", "aria-label": t("dupKindAll") },
    [["all", "dupKindAll"], ["dir", "dupKindDir"], ["file", "dupKindFile"]].map(([value, key]) => el("option", { value, selected: (ui.dupKind ?? "all") === value }, t(key))),
  );
  const count = el("span", { class: "count" });
  const truncated = el("p", { class: "index-note", hidden: true });
  const list = el("ul", { class: "dup-list" });
  const more = el("button", { class: "btn", type: "button", hidden: true }, t("dupMore"));
  let loaded = 0;
  let timer;

  const load = async (reset, keep = DUP_PAGE) => {
    const offset = reset ? 0 : loaded;
    const limit = reset ? Math.max(DUP_PAGE, keep) : DUP_PAGE;
    let d;
    try {
      d = await api("GET", `/api/duplicates?kind=${ui.dupKind ?? "all"}&q=${encodeURIComponent(ui.dupQuery ?? "")}&offset=${offset}&limit=${limit}`);
    } catch (err) {
      if (token === renderToken) setView(message(t("error", { message: err.message })));
      return;
    }
    if (token !== renderToken) return;
    if (d.state !== "ready") {
      if (d.state === "analyzing") {
        intro.textContent = t("dupAnalyzing", { percent: formatPercent(d.progress * 100) });
        setTimeout(() => load(true), 1500);
      } else {
        intro.textContent = d.state === "error" ? t("error", { message: d.error }) : t("dupNoIndex");
      }
      return;
    }
    intro.textContent = t("dupIntro", { min: formatSize(d.min_size) });
    meta.textContent = t("dupFound", { wasted: formatSize(d.total_wasted), groups: formatNumber(d.total_groups) }, { groups: d.total_groups });
    truncated.hidden = !d.truncated;
    truncated.textContent = t("dupTruncated", { count: formatNumber(5000) });
    count.textContent = t("dupMatching", { count: formatNumber(d.matching) }, { count: d.matching });
    const cards = d.groups.map((g) => dupCard(g, () => watchVerification(g.id)));
    if (reset) list.replaceChildren(...cards);
    else list.append(...cards);
    loaded = offset + d.groups.length;
    if (!d.matching) list.replaceChildren(el("li", { class: "empty" }, t("dupNoMatch")));
    more.hidden = loaded >= d.matching;
  };

  const watchVerification = async (groupId) => {
    const card = list.querySelector(`[data-group="${groupId}"]`);
    const box = card?.querySelector(".dup-actions");
    const progress = el("span", { class: "dup-progress" });
    const cancel = el("button", { class: "btn", type: "button", onclick: () => api("DELETE", "/api/duplicates/verify").catch(() => {}) }, t("cancel"));
    for (;;) {
      if (token !== renderToken) return;
      let s;
      try {
        s = await api("GET", "/api/duplicates/verify");
      } catch {
        return;
      }
      if (!s || s.group !== groupId) return;
      // "Inhalt prüfen" makes way for "Abbrechen" while the check runs, and comes back with the card: the focus goes along to "Abbrechen"
      const focused = box?.contains(document.activeElement);
      if (["pending", "running"].includes(s.state)) {
        const percent = s.bytes_total ? (s.bytes_done * 100) / s.bytes_total : 0;
        progress.textContent = t("dupVerifying", { done: formatSize(s.bytes_done), total: formatSize(s.bytes_total) });
        const shown = bar(percent, progress.textContent, true);
        if (cancel.parentNode === box) box.firstChild.replaceWith(shown); // "Abbrechen" stays, and keeps the focus
        else box?.replaceChildren(shown, progress, cancel);
        if (focused) cancel.focus({ preventScroll: true });
        await new Promise((resolve) => setTimeout(resolve, 500));
        continue;
      }
      if (s.state === "error") showToast(t("verFailed", { message: s.error }), true);
      if (s.state === "cancelled") showToast(t("verCancelled"));
      await load(true, loaded);
      if (focused) { // the result of the card gets the focus (its name when it has none), not "Inhalt prüfen", where one Enter more would check again
        const fresh = list.querySelector(`[data-group="${groupId}"]`);
        const said = fresh?.querySelector(".verdict") ?? fresh?.querySelector(".dup-title");
        said?.setAttribute("tabindex", "-1");
        said?.focus();
      }
      return;
    }
  };

  filter.addEventListener("input", () => {
    ui.dupQuery = filter.value;
    clearTimeout(timer);
    timer = setTimeout(() => load(true), 200);
  });
  kind.addEventListener("change", () => {
    ui.dupKind = kind.value;
    load(true);
  });
  more.addEventListener("click", () => load(false));

  setView(
    el("section", { class: "folder-head" },
      el("a", { class: "btn icon-btn", href: "#/", title: t("backToDrives"), "aria-label": t("backToDrives") }, icon("up")),
      el("div", { class: "folder-title" }, el("h1", {}, t("dupTitle")), meta)),
    intro,
    truncated,
    el("div", { class: "toolbar" }, filter, kind, count),
    list,
    el("div", { class: "actions more" }, more),
  );
  await load(true);
  // A check that is still running (e.g. after reloading the page) keeps its progress display.
  const running = await api("GET", "/api/duplicates/verify").catch(() => null);
  if (running && ["pending", "running"].includes(running.state)) watchVerification(running.group);
}

function dupCard(g, onVerify) {
  const v = g.verified;
  const clusterOf = new Map();
  let letter = 0;
  for (const cluster of v?.clusters ?? []) {
    const label = cluster.length > 1 ? String.fromCharCode(65 + letter++) : null;
    for (const path of cluster) clusterOf.set(path, label);
  }
  const multipleClusters = letter > 1;
  const memberRow = (path) => {
    let mark = null;
    if (v) {
      if (v.missing.includes(path)) mark = el("span", { class: "mark bad" }, t("verGone"));
      else if ((v.unreadable ?? []).includes(path)) mark = el("span", { class: "mark", title: t("verUnreadable") }, t("verLocked"));
      else if (clusterOf.get(path)) mark = el("span", { class: "mark good" }, multipleClusters ? `= ${clusterOf.get(path)}` : "✓");
      else mark = el("span", { class: "mark bad" }, t("verOther"));
    }
    const target = g.kind === "dir" ? path : parentOf(path);
    return el(
      "li",
      { class: "dup-member" },
      el("a", { class: "result-path", href: folderHref(target), title: `${t("openInApp")}: ${target}` }, `‎${path}‎`),
      v?.hardlinked.includes(path) ? el("span", { class: "mark", title: t("verHardlink") }, "🔗") : null,
      mark,
      el("button", { class: "btn icon-btn", type: "button", title: t("openExplorer"), "aria-label": `${t("openExplorer")}: ${path}`, onclick: () => reveal(path) }, icon("reveal")),
    );
  };
  const verdict = v
    ? el("p", { class: `verdict ${v.state}` },
        t({ identical: "verIdentical", partial: "verPartial", different: "verDifferent", missing: "verMissing", unreadable: "verUnreadable" }[v.state]),
        v.hardlinked.length ? ` · ${t("verHardlink")}` : "",
        ` · ${formatTime(v.verified_at)}`)
    : null;
  return el(
    "li",
    { class: "dup-group", "data-group": String(g.id) },
    el(
      "div",
      { class: "dup-head" },
      icon(g.kind === "dir" ? "dir" : "file", `icon kind-${g.kind === "dir" ? "dir" : "file"}`),
      el("div", { class: "dup-title" },
        el("strong", {}, g.name),
        el("small", {}, g.kind === "dir"
          ? t("dupGroupDir", { entries: formatNumber(g.entries), size: formatSize(g.size) }, { entries: g.entries })
          : t("dupGroupFile", { size: formatSize(g.size) }),
          ` · ${t("dupCopies", { count: g.members.length }, { count: g.members.length })}`)),
      el("span", { class: "dup-wasted" }, t("dupWasted", { wasted: formatSize(g.wasted) })),
    ),
    verdict,
    el("ul", { class: "dup-members" }, g.members.map(memberRow)),
    el("div", { class: "dup-actions" },
      el("button", { class: "btn", type: "button", onclick: async () => {
        try {
          await api("POST", `/api/duplicates/${g.id}/verify`);
        } catch (err) {
          showToast(t("error", { message: err.message }), true);
          return;
        }
        onVerify();
      } }, t("dupVerify"))),
  );
}

function resultRow(r) {
  const dir = parentOf(r.path);
  const name = r.kind === "dir"
    ? el("a", { class: "result-name", href: folderHref(r.path), title: t("openInApp") }, r.name)
    : el("span", { class: "result-name" }, r.name);
  return el(
    "li",
    { class: "entry result" },
    el(
      "div",
      { class: "result-main" },
      icon(r.kind, `icon kind-${r.kind}`),
      el("span", { class: "result-text" }, name, el("a", { class: "result-path", href: folderHref(dir), title: `${t("openInApp")}: ${dir}` }, `‎${dir}‎`)),
      el("span", { class: "entry-size" }, formatSize(r.size)),
    ),
    el("button", { class: "btn icon-btn", type: "button", title: t("openExplorer"), "aria-label": `${t("openExplorer")}: ${r.name}`, onclick: () => reveal(r.path) }, icon("reveal")),
  );
}

// ------------------------------------------------------------------ places
// The analysis looks the same for a drive and a phone; a place says where folders, sizes and Explorer come from.
const DRIVE = {
  href: folderHref,
  folder: (path) => api("GET", `/api/folder?path=${encodeURIComponent(path)}`),
  largest: (path) => api("GET", `/api/largest?path=${encodeURIComponent(path)}&limit=100`),
  status: () => api("GET", "/api/scans/current"),
  cancel: () => api("DELETE", "/api/scans/current"),
  rescan: (path) => renderFolder(path, ++renderToken, { forceScan: true }),
  reveal: (path) => reveal(path),
  canReveal: () => true,
  texts: { unreadable: "unreadable", largestIntro: "largestIntro", largestNone: "largestNone" },
};

/** A phone: everything comes from its own scan on the server, by its id and paths of that scan, never live from the phone. */
function phonePlace(id) {
  const base = `/api/phone-scans/${encodeURIComponent(id)}`;
  return {
    id,
    base,
    href: (path) => phoneHref(id, path),
    folder: (path) => api("GET", `${base}/folder?path=${encodeURIComponent(path)}`),
    largest: (path) => api("GET", `${base}/largest?path=${encodeURIComponent(path)}&limit=100`),
    status: async () => (await api("GET", base)).scan,
    cancel: () => api("DELETE", base),
    rescan: (path) => renderPhone(id, path, ++renderToken, { forceScan: true }),
    reveal: (path) => revealOnPhone(base, path),
    // Explorer shows the phone, then its storages: what it selects lies in one of them
    canReveal: (data, path) => Boolean(data.reveal && data.connected && path.includes("/")),
    texts: { unreadable: "phoneUnreadable", largestIntro: "phoneLargestIntro", largestNone: "phoneLargestNone" },
  };
}

const PHONE_REVEAL_ERRORS = {
  phone_not_found: "mRevealNoPhone",
  phone_ambiguous: "mRevealAmbiguous",
  folder_not_found: "phoneRevealNoFolder",
  folder_ambiguous: "mRevealAmbiguous",
  busy: "mRevealBusy",
  timeout: "mRevealTimeout",
  unsupported: "mRevealUnsupported",
  failed: "mRevealFailed",
  source_disconnected: "phoneNotConnected",
};

async function revealOnPhone(base, path) {
  try {
    const result = await api("POST", `${base}/reveal`, { path });
    showToast(t(result.selected ? "revealed" : "phoneRevealAbove"));
  } catch (err) {
    showToast(PHONE_REVEAL_ERRORS[err.code] ? t(PHONE_REVEAL_ERRORS[err.code]) : t("error", { message: err.message }), true);
  }
}

/** Why a phone is not scanned now; the same codes say why a scan of it stopped by itself. */
const PHONE_BUSY = { phone_in_run: "phoneInRun", phone_deleting: "phoneDeleting", phone_indexing: "phoneIndexing" };

function phoneErrorText(err) {
  if (PHONE_BUSY[err.code]) return t(PHONE_BUSY[err.code]);
  if (err.code === "source_disconnected") return t("phoneNotConnected");
  if (err.code === "not_found") return t("notFound");
  return t("error", { message: err.message });
}

function phoneCrumbs(data, place) {
  const parts = data.path ? data.path.split("/") : [];
  return [[data.phone, place.href("")], ...parts.map((part, i) => [part, place.href(parts.slice(0, i + 1).join("/"))])];
}

// ------------------------------------------------------------------ scanning
async function startScan(path, token) {
  try {
    await api("POST", "/api/scans", { path });
  } catch (err) {
    if (err.code !== "scan_running") throw err;
  }
  return watchScan(path, token);
}

/** Shows the progress of the running scan; resolves with its final status. */
async function watchScan(path, token, place = DRIVE) {
  const stats = {
    dirs: el("strong", {}, "0"),
    files: el("strong", {}, "0"),
    bytes: el("strong", {}, "0 B"),
    elapsed: el("strong", {}, "0 s"),
  };
  const heading = el("h1", {}, t("scanning", { path }));
  const note = el("p", { class: "intro" });
  const current = el("p", { class: "current", title: "" });
  const cancel = el("button", { class: "btn", type: "button", onclick: () => place.cancel().catch(() => {}) }, t("cancel"));
  setView(
    el(
      "section",
      { class: "panel scan", "aria-busy": "true" },
      heading,
      note,
      el("div", { class: "spinner", "aria-hidden": "true" }),
      el(
        "dl",
        { class: "stats" },
        el("div", {}, el("dt", {}, t("scanDirs")), el("dd", {}, stats.dirs)),
        el("div", {}, el("dt", {}, t("scanFiles")), el("dd", {}, stats.files)),
        el("div", {}, el("dt", {}, t("scanBytes")), el("dd", {}, stats.bytes)),
        el("div", {}, el("dt", {}, t("scanElapsed")), el("dd", {}, stats.elapsed)),
      ),
      current,
      el("div", { class: "actions" }, cancel),
    ),
  );

  for (;;) {
    const status = await place.status();
    if (token !== renderToken) return null;
    if (!status) return null;
    const p = status.progress;
    heading.textContent = t("scanning", { path: status.root });
    note.textContent = place.id || isInside(path, status.root) ? "" : t("scanningOther", { path: status.root }); // a phone: one scan of its own
    stats.dirs.textContent = formatNumber(p.dirs);
    stats.files.textContent = formatNumber(p.files);
    stats.bytes.textContent = formatSize(p.bytes);
    stats.elapsed.textContent = formatDuration((status.finished_at ?? Date.now() / 1000) - (status.started_at ?? Date.now() / 1000));
    current.textContent = `\u200E${p.current}\u200E`; // keeps "C:\..." readable in the rtl ellipsis trick
    current.title = p.current;
    if (!["pending", "running"].includes(status.state)) return status;
    await new Promise((resolve) => setTimeout(resolve, POLL_MS));
  }
}

// ------------------------------------------------------------------ folder
async function renderFolder(path, token, { forceScan = false } = {}) {
  renderCrumbs(path);
  document.title = `${path} – SizeSeekerWeb`;
  setView(el("p", { class: "loading" }, t("loading")));
  try {
    let data = forceScan ? null : await DRIVE.folder(path);
    if (token !== renderToken) return;
    if (!data || !data.scanned) {
      const running = await DRIVE.status();
      if (token !== renderToken) return;
      const status = running && ["pending", "running"].includes(running.state)
        ? await watchScan(path, token)
        : await startScan(path, token);
      if (token !== renderToken || !status) return;
      if (status.state === "cancelled") {
        scanStopped(t("cancelled"), scanAgainButton(path), el("a", { class: "btn", href: "#/" }, t("backToDrives")));
        return;
      }
      if (status.state === "error") {
        scanStopped(t("scanFailed", { message: status.error }), scanAgainButton(path));
        return;
      }
      if (!isInside(path, status.root)) {
        // Another folder's scan finished first - now scan this one.
        renderFolder(path, token);
        return;
      }
      data = await DRIVE.folder(path);
      if (token !== renderToken) return;
    }
    showFolder(data, token);
  } catch (err) {
    if (token !== renderToken) return;
    const text = err.code === "access_denied" ? t("accessDenied") : err.code === "not_found" ? t("notFound") : t("error", { message: err.message });
    setView(message(text, el("a", { class: "btn", href: "#/" }, t("backToDrives"))));
  }
}

function scanAgainButton(path, place = DRIVE) {
  return el("button", { class: "btn primary", type: "button", onclick: () => place.rescan(path) }, t("scanAgain"));
}

/** The message of a scan that did not finish, in place of its progress: "Abbrechen" goes, the message gets its focus,
 * not "Erneut scannen" (one Enter more would scan again), which the next Tab reaches. */
function scanStopped(text, again, ...more) {
  const focused = view.querySelector(".scan")?.contains(document.activeElement);
  const box = message(text, again, ...more);
  box.firstChild.setAttribute("tabindex", "-1");
  setView(box);
  if (focused) box.firstChild.focus();
}

/** A phone like a drive: shows its last scan, or scans it first (one scan per phone, like the button of a drive). */
async function renderPhone(id, path, token, { forceScan = false } = {}) {
  const place = phonePlace(id);
  const back = () => el("a", { class: "btn", href: "#/" }, t("backToDrives"));
  showCrumbs([[t("mTypePhone")]]);
  document.title = `${t("mTypePhone")} – SizeSeekerWeb`;
  setView(el("p", { class: "loading" }, t("loading")));
  try {
    let data = forceScan ? null : await place.folder(path).catch((err) => {
      if (err.code === "not_scanned") return null;
      throw err;
    });
    if (token !== renderToken) return;
    if (!data) {
      const running = await place.status();
      if (token !== renderToken) return;
      if (!running || !["pending", "running"].includes(running.state)) {
        try {
          await api("POST", place.base);
        } catch (err) {
          if (err.code !== "phone_scan_running") throw err;
        }
      }
      const status = await watchScan(path, token, place);
      if (token !== renderToken || !status) return;
      if (status.state === "cancelled") {
        const why = PHONE_BUSY[status.stopped_by] ? ` ${t(PHONE_BUSY[status.stopped_by])}` : "";
        scanStopped(`${t("cancelled")}${why}`, scanAgainButton(path, place), back());
        return;
      }
      if (status.state === "error") {
        scanStopped(t("scanFailed", { message: status.error }), scanAgainButton(path, place), back());
        return;
      }
      data = await place.folder(path);
      if (token !== renderToken) return;
    }
    showCrumbs(phoneCrumbs(data, place));
    document.title = `${data.name} – SizeSeekerWeb`;
    showFolder(data, token, place);
  } catch (err) {
    if (token !== renderToken) return;
    setView(message(phoneErrorText(err), back()));
  }
}

function showFolder(data, token, place = DRIVE) {
  const upHref = data.parent != null ? place.href(data.parent) : "#/"; // "" is the top of a phone
  const header = el(
    "section",
    { class: "folder-head" },
    el("a", { class: "btn icon-btn", href: upHref, title: t("up"), "aria-label": t("up") }, icon("up")),
    el(
      "div",
      { class: "folder-title" },
      el("h1", {}, data.name),
      el(
        "p",
        { class: "meta" },
        t("summary", { size: formatSize(data.size), files: formatNumber(data.files), dirs: formatNumber(data.dirs) }, { files: data.files, dirs: data.dirs }),
        data.scan ? el("span", {}, ` · ${t("scannedAt", { time: formatTime(data.scan.finished_at) })}`) : null,
      ),
    ),
    el(
      "div",
      { class: "actions" },
      place.canReveal(data, data.path) ? el("button", { class: "btn", type: "button", onclick: () => place.reveal(data.path) }, icon("reveal"), t("openExplorer")) : null,
      el("button", { class: "btn primary", type: "button", disabled: data.connected === false, onclick: () => place.rescan(data.path) }, icon("refresh"), t("rescan")),
    ),
  );
  const offline = data.connected === false ? el("p", { class: "warning", role: "note" }, t("phoneOffline", { time: formatTime(data.scan.finished_at) })) : null;
  const warning = data.errors ? el("p", { class: "warning", role: "note" }, t(place.texts.unreadable, { count: formatNumber(data.errors) }, { count: data.errors })) : null;
  const hidden = data.hidden > 0 ? el("p", { class: "intro hidden-note" }, t("phoneHiddenNote", { size: formatSize(data.hidden) })) : null;

  const treemapBox = el("div", { class: "treemap", role: "group", "aria-label": t("treemap") });
  const tabContents = el("button", { type: "button", role: "tab", id: "tab-contents" }, t("tabContents"));
  const tabLargest = el("button", { type: "button", role: "tab", id: "tab-largest" }, t("tabLargest"));
  const panel = el("div", { class: "tab-panel", role: "tabpanel" });

  const tabs = [[tabContents, "contents"], [tabLargest, "largest"]];
  const selectTab = (name) => {
    ui.tab = name;
    for (const [tab, key] of tabs) {
      tab.setAttribute("aria-selected", String(name === key));
      tab.setAttribute("tabindex", name === key ? "0" : "-1"); // Tab reaches the chosen one, the arrow keys the other
    }
    panel.setAttribute("aria-labelledby", name === "contents" ? "tab-contents" : "tab-largest");
    if (name === "contents") renderContents(panel, data, place);
    else renderLargest(panel, data, token, place);
  };
  tabContents.addEventListener("click", () => selectTab("contents"));
  tabLargest.addEventListener("click", () => selectTab("largest"));
  // as in the ARIA pattern for tabs: the arrow keys (round), Home and End choose a tab and focus it
  const onKey = (event) => {
    const at = tabs.findIndex(([tab]) => tab === event.target);
    const to = { ArrowLeft: at - 1, ArrowRight: at + 1, Home: 0, End: tabs.length - 1 }[event.key];
    if (at < 0 || to === undefined || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return; // Alt+Left: back in the browser
    event.preventDefault();
    const [tab, key] = tabs[(to + tabs.length) % tabs.length];
    tab.focus();
    if (key !== ui.tab) selectTab(key);
  };

  setView(header, offline, warning, hidden, treemapBox, el("div", { class: "tabs", role: "tablist", onkeydown: onKey }, tabContents, tabLargest), panel);
  drawTreemap(treemapBox, data.entries, place, data.hidden > 0 ? [{ kind: "hidden", name: t("phoneHidden"), size: data.hidden }] : []);
  selectTab(ui.tab);
}

/** The tiles, largest first. ``extra``: tiles that are no entry of the folder, e.g. what a phone does not show. */
function treemapTiles(entries, extra = []) {
  const items = entries.filter((e) => e.size > 0).sort((a, b) => b.size - a.size);
  const shown = items.slice(0, TREEMAP_MAX);
  const rest = items.slice(TREEMAP_MAX);
  if (rest.length) shown.push({ kind: "rest", name: t("others", { count: rest.length }), size: rest.reduce((s, e) => s + e.size, 0) });
  if (extra.length) {
    shown.push(...extra);
    shown.sort((a, b) => b.size - a.size);
  }
  return shown;
}

function drawTreemap(box, entries, place = DRIVE, extra = []) {
  const shown = treemapTiles(entries, extra);
  const total = shown.reduce((s, e) => s + e.size, 0);

  const layout = () => {
    const { width, height } = box.getBoundingClientRect();
    const rects = squarify(shown.map((e) => e.size), 0, 0, width, height);
    box.replaceChildren(
      ...rects.map((r, i) => {
        const entry = shown[i];
        const share = (entry.size * 100) / total;
        const tip = `${entry.name} – ${formatSize(entry.size)} (${formatPercent(share)})`;
        const big = r.w > 70 && r.h > 34;
        const attrs = {
          class: `tile kind-${entry.kind}`,
          title: tip,
          style: { left: `${r.x}px`, top: `${r.y}px`, width: `${r.w}px`, height: `${r.h}px`, "--shade": String(i % 6) },
        };
        const label = big ? [el("span", { class: "tile-name" }, entry.name), el("span", { class: "tile-size" }, formatSize(entry.size))] : [];
        return entry.kind === "dir"
          ? el("a", { ...attrs, href: place.href(entry.path), "aria-label": tip }, label)
          : el("div", { ...attrs, role: "img", "aria-label": tip }, label);
      }),
    );
  };
  if (!shown.length) {
    box.hidden = true;
    return;
  }
  layout();
  const observer = new ResizeObserver(() => (box.isConnected ? layout() : observer.disconnect()));
  observer.observe(box);
}

const SORTERS = {
  "size-desc": (a, b) => (b.size ?? -1) - (a.size ?? -1) || a.name.localeCompare(b.name),
  "size-asc": (a, b) => (a.size ?? -1) - (b.size ?? -1) || a.name.localeCompare(b.name),
  "name-asc": (a, b) => a.name.localeCompare(b.name, getLang(), { numeric: true }),
  "name-desc": (a, b) => b.name.localeCompare(a.name, getLang(), { numeric: true }),
  kind: (a, b) => a.kind.localeCompare(b.kind) || (b.size ?? -1) - (a.size ?? -1),
};

function renderContents(panel, data, place = DRIVE) {
  const filter = el("input", { type: "search", class: "input", placeholder: t("filter"), "aria-label": t("filterLabel"), value: ui.filter });
  const sort = el(
    "select",
    { class: "input", "aria-label": t("sort") },
    ["size-desc", "size-asc", "name-asc", "name-desc", "kind"].map((key) =>
      el("option", { value: key, selected: ui.sort === key }, t({ "size-desc": "sortSizeDesc", "size-asc": "sortSizeAsc", "name-asc": "sortNameAsc", "name-desc": "sortNameDesc", kind: "sortKind" }[key])),
    ),
  );
  const count = el("span", { class: "count" });
  const list = el("ul", { class: "entries" });

  const update = () => {
    const needle = ui.filter.trim().toLowerCase();
    const rows = data.entries.filter((e) => !needle || e.name.toLowerCase().includes(needle)).sort(SORTERS[ui.sort]);
    count.textContent = t("entries", { count: formatNumber(rows.length) }, { count: rows.length });
    if (!data.entries.length) list.replaceChildren(el("li", { class: "empty" }, t("empty")));
    else if (!rows.length) list.replaceChildren(el("li", { class: "empty" }, t("noMatch")));
    else list.replaceChildren(...rows.map((entry) => entryRow(entry, data, place)));
  };
  filter.addEventListener("input", () => {
    ui.filter = filter.value;
    update();
  });
  sort.addEventListener("change", () => {
    ui.sort = sort.value;
    update();
  });
  panel.replaceChildren(el("div", { class: "toolbar" }, filter, sort, count), list);
  update();
}

function revealButton(path, name, data, place) {
  if (!place.canReveal(data, path)) return null;
  return el("button", { class: "btn icon-btn", type: "button", title: t("openExplorer"), "aria-label": `${t("openExplorer")}: ${name}`, onclick: () => place.reveal(path) }, icon("reveal"));
}

function entryRow(entry, data, place = DRIVE) {
  const sizeText = entry.kind === "link" ? t("link") : entry.size == null ? t("notScanned") : formatSize(entry.size);
  const main = [
    icon(entry.kind, `icon kind-${entry.kind}`),
    el("span", { class: "entry-name", title: entry.name }, entry.name),
    el("span", { class: "entry-share" }, bar(entry.percent), el("span", { class: "pct" }, formatPercent(entry.percent))),
    el("span", { class: "entry-size" }, sizeText),
  ];
  return el(
    "li",
    { class: "entry" },
    entry.kind === "dir" ? el("a", { class: "entry-main", href: place.href(entry.path) }, main) : el("div", { class: "entry-main" }, main),
    revealButton(entry.path, entry.name, data, place),
  );
}

async function renderLargest(panel, data, token, place = DRIVE) {
  panel.replaceChildren(el("p", { class: "loading" }, t("loading")));
  let files;
  try {
    files = await place.largest(data.path);
  } catch (err) {
    if (token === renderToken) panel.replaceChildren(el("p", { class: "warning" }, t("error", { message: err.message })));
    return;
  }
  if (token !== renderToken || ui.tab !== "largest") return;
  if (!files.length) {
    panel.replaceChildren(el("p", { class: "intro" }, t(place.texts.largestIntro)), el("p", { class: "empty" }, t(place.texts.largestNone)));
    return;
  }
  const base = data.path.replace(/[\\/]$/, "");
  const largest = files[0].size;
  panel.replaceChildren(
    el("p", { class: "intro" }, t(place.texts.largestIntro)),
    el(
      "table",
      { class: "largest" },
      el("thead", {}, el("tr", {}, el("th", { scope: "col" }, t("name")), el("th", { scope: "col" }, t("folder")), el("th", { scope: "col", class: "num" }, t("size")), el("th", { scope: "col" }, el("span", { class: "sr-only" }, t("openExplorer"))))),
      el(
        "tbody",
        {},
        files.map((f) => {
          const dir = f.path.slice(0, f.path.length - f.name.length).replace(/[\\/]$/, "");
          const rel = dir.length > base.length ? `…${base ? "" : "/"}${dir.slice(base.length)}` : ""; // the top of a phone is ""
          return el(
            "tr",
            {},
            el("td", { class: "file-cell" }, icon(f.kind, `icon kind-${f.kind}`), el("span", { title: f.path }, f.name)),
            el("td", { class: "dir-cell", title: dir }, dir.length > base.length ? el("a", { href: place.href(dir) }, rel) : "."),
            el("td", { class: "num" }, el("span", { class: "size-with-bar" }, bar((f.size * 100) / largest, formatSize(f.size), true), formatSize(f.size))),
            el("td", {}, revealButton(f.path, f.name, data, place)),
          );
        }),
      ),
    ),
  );
}

// ------------------------------------------------------------------ router
function syncNav(media) {
  for (const link of document.querySelectorAll("[data-nav]")) {
    link.textContent = t(link.dataset.nav);
    const active = (link.dataset.nav === "media") === media;
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  view.classList.toggle("wide", media);
}

function route() {
  const token = ++renderToken;
  const hash = location.hash || "#/";
  const media = /^#\/media(\/|$)/.test(hash);
  syncNav(media);
  showCrumbs(); // pages with a path below the section add it
  if (media) {
    renderMedia(hash.slice("#/media".length), { driveCard, driveSpace }); // keeps its own layout and focus between media routes
    return;
  }
  const match = hash.match(/^#\/folder\/(.+)$/);
  const phone = hash.match(/^#\/phone\/([^/]+)\/?(.*)$/);
  if (match || phone) {
    let path, id;
    try {
      path = decodeURIComponent(match ? match[1] : phone[2]);
      id = phone && decodeURIComponent(phone[1]);
    } catch {
      location.hash = "#/";
      return;
    }
    if (match) renderFolder(path, token);
    else renderPhone(id, path, token);
  } else if (hash === "#/duplicates") {
    renderDuplicates(token);
  } else {
    renderDrives(token);
  }
  view.focus({ preventScroll: true });
}

function initLanguage() {
  const buttons = document.querySelectorAll("[data-lang]");
  const sync = () => buttons.forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.lang === getLang())));
  buttons.forEach((b) =>
    b.addEventListener("click", () => {
      if (b.dataset.lang === getLang()) return;
      setLang(b.dataset.lang);
      sync();
      route();
      b.focus({ preventScroll: true }); // the page is the same in the other language: the focus stays here, not on the page
    }),
  );
  sync();
}

initLanguage();
window.addEventListener("hashchange", route);
route();
