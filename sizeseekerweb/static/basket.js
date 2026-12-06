// The collecting basket ("Sammelkorb") of the media area.
//
// A small store with a fixed interface so the backing can change without
// touching the UI: today the basket lives in memory only (lost on reload);
// a later version can mirror it to the plan API (GET/PUT /api/media/plan)
// behind the same methods - reads stay synchronous from the local copy,
// writes are pushed after the change event has fired.
//
// An entry identifies one file by (source id, relative path) and carries
// what the UI shows without asking the server again:
//   { source, path, name, size, kind: "image" | "video", sourceName }

export function basketKey(source, path) {
  return `${source}\u0000${path}`;
}

class BasketStore {
  #items = new Map(); // key -> entry, in the order they were added
  #events = new EventTarget();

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
      });
      added.push(key);
    }
    if (added.length) this.#emit("add", added);
    return added.length;
  }

  /** Removes the file (source, path); true if it was in the basket. */
  remove(source, path) {
    const key = basketKey(source, path);
    if (!this.#items.delete(key)) return false;
    this.#emit("remove", [key]);
    return true;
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
    this.#emit("clear", keys);
  }

  get count() {
    return this.#items.size;
  }

  get totalSize() {
    let sum = 0;
    for (const entry of this.#items.values()) sum += entry.size || 0;
    return sum;
  }

  /** listener({ type: "add" | "remove" | "clear", keys }) after every change; returns an unsubscribe function. */
  onChange(listener) {
    const handler = (event) => listener(event.detail);
    this.#events.addEventListener("change", handler);
    return () => this.#events.removeEventListener("change", handler);
  }

  #emit(type, keys) {
    this.#events.dispatchEvent(new CustomEvent("change", { detail: { type, keys } }));
  }
}

export const basket = new BasketStore();
