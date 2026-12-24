// The collecting basket ("Sammelkorb") of the media area and the target folder
// chosen for each file.
//
// Reads are synchronous from the local copy. The copy is loaded from the plan
// API (GET /api/media/plan) and written back as a whole (PUT) shortly after a
// change. With two open tabs the last write wins; a tab that gets the focus
// loads the stored plan again. The plan is only remembered here; transfer.js has
// the server execute what is stored, after save().
// When a target folder is renamed, the server changes the stored plan itself and
// the local copy follows (renameTarget).
//
// An entry identifies one file by (source id, relative path) and carries
// what the UI shows without asking the server again:
//   { source, path, name, size, kind: "image" | "video", sourceName, addedAt,
//     target: absolute folder | null, connected, indexed }
import { formatNumber, t } from "./i18n.js";
import { ApiError, api, showToast } from "./ui.js";

const PLAN_URL = "/api/media/plan";
const SAVE_DELAY_MS = 400;
const RETRY_MS = 8000;
const KEEPALIVE_MAX = 60000; // browsers refuse larger requests that outlive the page

export function basketKey(source, path) {
  return `${source}\u0000${path}`;
}

/** What ``path`` is called after the folder ``from`` was renamed to ``to``; only whole names count. */
export function movedPath(path, from, to) {
  const rest = path.slice(from.length);
  return path.slice(0, from.length).toLowerCase() === from.toLowerCase() && (!rest || rest.startsWith("\\")) ? to + rest : path;
}

function fromServer(e) {
  return {
    source: e.source, path: e.path, name: e.name, size: e.size, kind: e.kind, sourceName: e.source_name,
    addedAt: e.added_at, target: e.target, connected: e.connected, indexed: e.indexed,
  };
}

function toServer(e) {
  return {
    source: e.source, path: e.path, name: e.name, size: e.size ?? 0, kind: e.kind, source_name: e.sourceName.slice(0, 300),
    added_at: e.addedAt, target: e.target,
  };
}

class BasketStore {
  #items = new Map(); // key -> entry, in the order they were added
  #events = new EventTarget();
  #loaded = false; // nothing is written before the stored plan is known
  #dirty = false; // local changes not written yet
  #saving = false;
  #failed = false; // the last write did not reach the server (told once)
  #changes = 0; // counts local changes, to notice one during a request
  #timer = null;
  #loading = null;
  #writing = null; // the last write, also when it is over
  #held = null; // promise while the server renames a target folder: what is changed here meanwhile is written afterwards
  #refused = 0; // counts writes the server did not accept
  #maxEntries = null;

  /** Adds one entry or a list of entries; already contained files are skipped. */
  add(entries) {
    const added = [];
    for (const entry of Array.isArray(entries) ? entries : [entries]) {
      const key = basketKey(entry.source, entry.path);
      if (this.#items.has(key)) continue;
      this.#items.set(key, {
        source: entry.source,
        path: entry.path,
        name: entry.name,
        size: entry.size ?? null,
        kind: entry.kind,
        sourceName: entry.sourceName ?? "",
        addedAt: Date.now() / 1000,
        target: null,
        connected: true,
        indexed: true,
      });
      added.push(key);
    }
    if (added.length) this.#changed("add", added);
    return added.length;
  }

  /** Removes the file (source, path); true if it was in the basket. */
  remove(source, path) {
    return this.removeAll([basketKey(source, path)]) > 0;
  }

  /** Removes the files with these keys; the number of those that were in the basket. */
  removeAll(keys) {
    const removed = keys.filter((key) => this.#items.delete(key));
    if (removed.length) this.#changed("remove", removed);
    return removed.length;
  }

  /** Sets the target folder of the files with these keys (null: no target); the number of changed files. */
  assign(keys, target) {
    const changed = keys.filter((key) => this.#items.has(key) && this.#items.get(key).target !== target);
    for (const key of changed) this.#items.get(key).target = target;
    if (changed.length) this.#changed("assign", changed);
    return changed.length;
  }

  has(source, path) {
    return this.#items.has(basketKey(source, path));
  }

  /** A copy of all entries, oldest first. */
  list() {
    return [...this.#items.values()].map((entry) => ({ ...entry }));
  }

  clear() {
    if (!this.#items.size) return;
    const keys = [...this.#items.keys()];
    this.#items.clear();
    this.#changed("clear", keys);
  }

  get count() {
    return this.#items.size;
  }

  get assignedCount() {
    let n = 0;
    for (const entry of this.#items.values()) if (entry.target) n += 1;
    return n;
  }

  get totalSize() {
    let sum = 0;
    for (const entry of this.#items.values()) sum += entry.size || 0;
    return sum;
  }

  /** listener({ type: "add" | "remove" | "assign" | "clear" | "load", keys }) after every change; returns an unsubscribe function. */
  onChange(listener) {
    const handler = (event) => listener(event.detail);
    this.#events.addEventListener("change", handler);
    return () => this.#events.removeEventListener("change", handler);
  }

  #emit(type, keys) {
    this.#events.dispatchEvent(new CustomEvent("change", { detail: { type, keys } }));
  }

  #changed(type, keys) {
    this.#changes += 1;
    this.#dirty = true;
    this.#schedule(SAVE_DELAY_MS);
    this.#emit(type, keys);
  }

  // ---------------------------------------------------------------- plan API
  /** Loads the stored plan. Unsaved local changes are kept: then there is nothing to load. */
  load() {
    if (this.#held) return Promise.resolve(); // comes afterwards
    this.#loading ??= this.#load().finally(() => (this.#loading = null));
    return this.#loading;
  }

  async #load() {
    if (this.#loaded && (this.#dirty || this.#saving)) {
      if (!this.#saving) await this.flush(); // e.g. the server is back
      return;
    }
    const before = this.#changes;
    let plan;
    try {
      plan = await api("GET", PLAN_URL);
    } catch (err) {
      if (!this.#loaded) {
        showToast(t("mPlanLoadFailed", { message: err.message }), true);
        this.#schedule(RETRY_MS);
      }
      return;
    }
    if (this.#loaded && before !== this.#changes) return; // changed here meanwhile: the local state is written next
    this.#maxEntries = plan.max_entries;
    const items = new Map(plan.entries.map((e) => [basketKey(e.source, e.path), fromServer(e)]));
    if (!this.#loaded) {
      // collected before the stored plan arrived
      for (const [key, entry] of this.#items) if (!items.has(key)) items.set(key, entry);
      this.#loaded = true;
    }
    const same = JSON.stringify([...items]) === JSON.stringify([...this.#items]);
    this.#items = items;
    if (!same) this.#emit("load", [...items.keys()]);
    if (this.#dirty) this.#schedule(SAVE_DELAY_MS);
  }

  #schedule(delay) {
    clearTimeout(this.#timer);
    this.#timer = setTimeout(() => (this.#loaded ? this.flush() : this.load()), delay);
  }

  /** Writes local changes now. ``leaving``: the page is being closed. */
  async flush({ leaving = false } = {}) {
    if (!this.#loaded || !this.#dirty || ((this.#saving || this.#held) && !leaving)) return;
    this.#writing = this.#write(leaving);
    await this.#writing;
  }

  async #write(leaving) {
    clearTimeout(this.#timer);
    const body = { entries: [...this.#items.values()].map(toServer) };
    this.#saving = true;
    this.#dirty = false;
    try {
      await api("PUT", PLAN_URL, body, leaving && JSON.stringify(body).length * 2 < KEEPALIVE_MAX ? { keepalive: true } : {});
      this.#saving = false;
      this.#failed = false;
      if (this.#dirty) this.#schedule(SAVE_DELAY_MS); // changed during the request
    } catch (err) {
      this.#saving = false;
      if (err.status >= 400 && err.status < 500) {
        // refused: show again what is really stored
        this.#dirty = this.#failed = false;
        this.#refused += 1;
        showToast(this.#refusal(err), true);
        await this.#load(); // not load(): that may be waiting for this very write
        return;
      }
      this.#dirty = true;
      if (!this.#failed) showToast(t("mPlanSaveFailed", { message: err.message }), true);
      this.#failed = true;
      this.#schedule(RETRY_MS);
    }
  }

  /** Writes every change made here, also those made meanwhile, as far as the server can be reached. */
  async #settle() {
    if (!this.#loaded) await this.load();
    if (!this.#loaded) return;
    do {
      await this.#held;
      await this.#loading;
      await this.#writing;
      await this.flush();
    } while (!this.#failed && (this.#dirty || this.#saving || this.#loading));
  }

  /** Writes every change now. True: the stored plan is the one shown here; false: something was not accepted. */
  async save() {
    const before = this.#refused;
    await this.#settle();
    return this.#loaded && !this.#dirty && this.#refused === before;
  }

  /**
   * Renames a target folder. ``rename()`` has the server do it, which changes the stored plan as well, and
   * returns the new path. Before that every change made here is written, and afterwards the plan is loaded:
   * the targets stored by the server are never overwritten with the old ones.
   */
  async renameTarget(path, rename) {
    const unsaved = () => new ApiError("The basket cannot be saved", 0, "basket_not_saved");
    await this.#settle();
    if (!this.#loaded || this.#dirty) throw unsaved();
    const moved = [];
    let refused = false;
    let release;
    this.#held = new Promise((resolve) => (release = resolve));
    try {
      const now = await rename();
      for (const [key, entry] of this.#items) {
        const target = entry.target && movedPath(entry.target, path, now);
        if (target === entry.target) continue;
        entry.target = target;
        moved.push(key);
      }
      return now;
    } catch (err) {
      refused = err.status >= 400 && err.status < 500; // nothing happened
      throw err;
    } finally {
      this.#held = null;
      release();
      if (moved.length) this.#emit("load", moved);
      if (this.#dirty) this.#schedule(SAVE_DELAY_MS);
      else if (!refused) this.load();
    }
  }

  #refusal(err) {
    if (err.code === "too_many_entries" || err.code === "plan_too_large") return t("mPlanFull", { count: formatNumber(this.#maxEntries) }, { count: this.#maxEntries });
    if (["target_not_found", "invalid_target", "not_local"].includes(err.code)) return t("mPlanTargetRefused");
    if (err.code === "on_phone") return t("mPlanTargetOnPhone");
    return t("mPlanRefused", { message: err.message });
  }
}

export const basket = new BasketStore();

window.addEventListener("pagehide", () => basket.flush({ leaving: true }));
