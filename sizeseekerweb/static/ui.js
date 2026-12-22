// Small helpers shared by the views (app.js, media.js, transfer.js).
import { formatNumber, formatSize, t } from "./i18n.js";

export const POLL_IDLE_MS = 4000; // the media area asks this often while nothing is going on ...
export const SOURCES_EVERY = 4; // ... and every so many times for the sources, too (device plugged in?)

const crumbs = document.getElementById("crumbs");
const toast = document.getElementById("toast");

// Does the page have a scrollbar? Its room is kept while a dialog stops the page from scrolling, see style.css.
const page = document.documentElement;
new ResizeObserver(() => page.classList.toggle("scrolls", window.innerWidth > page.offsetWidth)).observe(page);

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value == null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "style") for (const [prop, v] of Object.entries(value)) node.style.setProperty(prop, v);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child == null || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

const ICONS = {
  drive: '<path d="M3 13h18v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z"/><path d="M5 13 7.5 5h9L19 13"/><circle cx="17" cy="16.5" r="1"/>',
  dir: '<path d="M3 6a1 1 0 0 1 1-1h5l2 2h9a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z"/>',
  file: '<path d="M6 3h8l4 4v13a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z"/><path d="M14 3v4h4"/>',
  image: '<rect x="3" y="4" width="18" height="16" rx="1"/><circle cx="9" cy="10" r="2"/><path d="m21 17-5-5-9 8"/>',
  link: '<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1"/><path d="M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>',
  other: '<circle cx="12" cy="12" r="8"/><path d="M12 8v5M12 16h.01"/>',
  up: '<path d="M12 19V5M5 12l7-7 7 7"/>',
  reveal: '<path d="M14 4h6v6M20 4l-9 9"/><path d="M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>',
  refresh: '<path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 5v6h-6"/>',
  video: '<rect x="3" y="5" width="13" height="14" rx="1"/><path d="m16 10 5-3v10l-5-3"/>',
  play: '<path d="M7 4.5v15l12-7.5z"/>',
  player: '<rect x="3" y="4" width="18" height="16" rx="1"/><path d="M3 8h18"/><path d="M10 11v6l5-3z"/>',
  phone: '<rect x="7" y="2" width="10" height="20" rx="2"/><path d="M11 18h2"/>',
  usb: '<path d="M12 3v14"/><path d="m9 6 3-3 3 3"/><path d="M12 13 7 10V8M12 15l5-3V9"/><circle cx="12" cy="19" r="2"/>',
  close: '<path d="M6 6l12 12M18 6 6 18"/>',
  prev: '<path d="m15 5-7 7 7 7"/>',
  next: '<path d="m9 5 7 7-7 7"/>',
  chevron: '<path d="m9 6 6 6-6 6"/>',
  grid: '<rect x="4" y="4" width="7" height="7" rx="1"/><rect x="13" y="4" width="7" height="7" rx="1"/><rect x="4" y="13" width="7" height="7" rx="1"/><rect x="13" y="13" width="7" height="7" rx="1"/>',
  list: '<path d="M9 6h11M9 12h11M9 18h11"/><path d="M4 6h1M4 12h1M4 18h1"/>',
  check: '<path d="m5 12 5 5 9-10"/>',
  pencil: '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="m13 7 4 4"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  basket: '<path d="M3 10h18l-1.8 9a1 1 0 0 1-1 .8H5.8a1 1 0 0 1-1-.8z"/><path d="m7.5 10 3-6M16.5 10l-3-6M9.5 13.5v3M14.5 13.5v3"/>',
  eye: '<path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
};

export function icon(name, cls = "icon") {
  const span = el("span", { class: cls, "aria-hidden": "true" });
  span.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${ICONS[name] || ICONS.other}</svg>`;
  return span;
}

/** replaceChildren that skips null/false (like el). */
export function fill(node, ...children) {
  node.replaceChildren(...children.flat().filter((child) => child != null && child !== false));
}

export function bar() {
  const fill = el("span", { class: "bar-fill", style: { width: "0%" } });
  return { node: el("span", { class: "bar level-neutral", "aria-hidden": "true" }, fill), fill };
}

/** Re-runs ``render`` and puts the focus (and the cursor) back on the element with the same data-focus key. */
export function keepFocus(container, render) {
  const active = document.activeElement;
  const key = active && container.contains(active) ? active.dataset.focus : null;
  const cursor = key && active.selectionStart != null ? [active.selectionStart, active.selectionEnd, active.selectionDirection] : null;
  render();
  const node = key && [...container.querySelectorAll("[data-focus]")].find((other) => other.dataset.focus === key);
  if (!node) return;
  node.focus({ preventScroll: true });
  if (cursor) node.setSelectionRange(...cursor);
}

/** "3 Dateien · 12 MB" */
export function filesText(items) {
  const size = items.reduce((sum, item) => sum + (item.size || 0), 0);
  return t(items.length === 1 ? "mBasketSumOne" : "mBasketSum", { count: formatNumber(items.length), size: formatSize(size) });
}

let crumbParts = []; // [text, href, the nodes that show it]
let crumbMore = null; // "…" for the folders in front that do not fit

/** The path below the active section as [text, href] pairs; the last one is the current page. */
export function showCrumbs(items = []) {
  const last = items.length - 1;
  const sep = () => el("span", { class: "sep", "aria-hidden": "true" }, "›");
  crumbParts = items.map(([text, href], i) => [text, href, i === last
    ? [el("span", { "aria-current": "page" }, text)]
    : [el("a", { href }, text), sep()]]);
  crumbMore = [el("a", {}, "…"), sep()];
  crumbs.replaceChildren(...(items.length ? crumbMore : []), ...crumbParts.flatMap(([, , nodes]) => nodes));
  if (items.length) crumbs.title = items.map(([text]) => text).join(" › ");
  else crumbs.removeAttribute("title");
  fitCrumbs();
}

/** Leaves out folders from the front until the rest fits; the current one always stays (style.css shortens it if need be). */
function fitCrumbs() {
  if (!crumbParts.length) return;
  const show = (nodes, visible) => nodes.forEach((node) => (node.hidden = !visible));
  // to the part of a pixel: scrollWidth and clientWidth are rounded, and less than a pixel too much cuts off its end
  const current = crumbParts.at(-1)[2][0];
  const fits = () => current.getBoundingClientRect().right <= crumbs.getBoundingClientRect().right;
  crumbs.classList.add("measuring"); // the current folder in its full width
  let hidden = 0;
  for (; hidden < crumbParts.length; hidden++) {
    show(crumbMore, hidden > 0);
    crumbParts.forEach(([, , nodes], i) => show(nodes, i >= hidden));
    if (hidden === crumbParts.length - 1 || fits()) break;
  }
  crumbs.classList.remove("measuring");
  if (!hidden) return;
  crumbMore[0].href = crumbParts[hidden - 1][1]; // one step further up than what is shown
  crumbMore[0].setAttribute("aria-label", t("crumbsHidden", { path: crumbParts.slice(0, hidden).map(([text]) => text).join(" › ") }));
}

new ResizeObserver(fitCrumbs).observe(crumbs);

export class ApiError extends Error {
  /** ``info``: everything the server said about it, e.g. the drives without enough space. */
  constructor(message, status, code, info = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.info = info;
  }
}

/** ``extra``: further fetch options, e.g. { keepalive: true }. */
export async function api(method, url, body, extra = {}) {
  const options = { ...extra, method, headers: {} };
  if (method !== "GET") {
    options.headers["X-SizeSeeker"] = "1";
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
  }
  let response;
  try {
    response = await fetch(url, options);
  } catch {
    throw new ApiError(t("serverDown"), 0, "offline");
  }
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = data?.detail;
    throw new ApiError(detail?.message || response.statusText, response.status, detail?.code, detail ?? {});
  }
  return data;
}

export function showToast(message, isError = false) {
  toast.textContent = message;
  toast.className = isError ? "toast error" : "toast";
  toast.hidden = false;
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => (toast.hidden = true), 3500);
}

export async function reveal(path) {
  try {
    await api("POST", "/api/reveal", { path });
    showToast(t("revealed"));
  } catch (err) {
    showToast(t("error", { message: err.message }), true);
  }
}
