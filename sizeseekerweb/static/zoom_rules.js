// How the enlarged view in media.js zooms, without any page: where the picture goes, how far it can be zoomed and
// moved, when the original is loaded and what a double click does. Imports nothing, so that the tests can run it.
//
// A view is { zoom, x, y }: ``zoom`` 1 is the picture fitted into its frame, ``x`` and ``y`` is how far its middle is
// from the middle of the frame. ``base`` is the size of the fitted picture. All in CSS pixels; points, too, are
// measured from the middle of the frame. ``picture`` is the size of the file in its own pixels.

export const FITTED = { zoom: 1, x: 0, y: 0 };
const PREVIEW_ZOOM = 4; // how far without the original
const PIXEL_SIZE = 4; // screen pixels one pixel of the original can become
const SMALL_ZOOM = 2; // of a double click on a still, or if 100 % would not be larger than the fitted picture
const DRAG_PX = 4; // a click may move as far
export const NOTCH = 1.25; // one notch of the mouse wheel, one press of a key
const NOTCH_PX = 100;
const LINE_PX = NOTCH_PX / 3; // Windows scrolls 3 lines with a notch
const PINCH_PX = 100; // browsers send a pinch as a wheel with ctrlKey and 100 * ln(factor)

/** The size of a picture (``ratio``: width / height) that is as large as ``frame`` allows. */
export function fitted(frame, ratio) {
  const w = Math.min(frame.w, frame.h * ratio);
  return { w, h: w / ratio };
}

/** The zoom at which one pixel of ``picture`` is one pixel of the screen. ``dpr``: devicePixelRatio. */
export const actualSize = (base, picture, dpr) => picture.w / (base.w * dpr);

/** ``original``: its size once it is shown, or null. Never less than before it came. */
export function maxZoom(base, original, dpr) {
  return original ? Math.max(PREVIEW_ZOOM, PIXEL_SIZE * actualSize(base, original, dpr)) : PREVIEW_ZOOM;
}

/** The frame stays filled where the picture is larger, and the picture in the middle where it is smaller. */
export function clamped({ zoom, x, y }, base, frame) {
  const limit = (value, size, room) => {
    const most = Math.max(0, (size * zoom - room) / 2);
    return Math.max(-most, Math.min(most, value)) || 0; // no -0
  };
  return { zoom, x: limit(x, base.w, frame.w), y: limit(y, base.h, frame.h) };
}

/** Which part of the picture is at ``point``: 0 is its middle, -0.5 and 0.5 are its edges. */
export const partAt = (view, point, base) => ({
  x: (point.x - view.x) / (base.w * view.zoom),
  y: (point.y - view.y) / (base.h * view.zoom),
});

/** Zooms to ``zoom`` with ``part`` of the picture at ``point``, as far as ``clamped`` allows; else with what is there now. */
export function zoomed(view, zoom, point, { base, frame, max }, part = partAt(view, point, base)) {
  const next = Math.max(1, Math.min(max, zoom));
  return clamped({ zoom: next, x: point.x - part.x * base.w * next, y: point.y - part.y * base.h * next }, base, frame);
}

/**
 * Is the mouse still where the wheel zoomed last, and the picture where that left it? ``aim``: { point, part, view } of
 * that notch. Then the wheel goes on with the same ``part``: a narrow picture stays in the middle at first, so that it
 * slips away from the mouse and comes back as soon as it is wide enough (or does not reach the mouse while it shrinks).
 */
export const keepsAim = (aim, view, point) => Boolean(aim) && aim.view === view && !isDrag(point.x - aim.point.x, point.y - aim.point.y);

/** The fitted picture has another size, as the window or the picture changed: same zoom, same part of the picture. */
export function refitted(view, before, { base, frame, max }) {
  const moved = { zoom: view.zoom, x: (view.x * base.w) / before.w, y: (view.y * base.h) / before.h };
  return zoomed(moved, moved.zoom, { x: 0, y: 0 }, { base, frame, max });
}

/**
 * The ratio to show ``original`` with instead of ``preview``. The preview was rounded to whole pixels, so its ratio
 * differs a little: keeping it, nothing moves. Only a really different picture gets its own.
 */
export function swappedRatio(preview, original) {
  const scale = Math.max(preview.w, preview.h) / Math.max(original.w, original.h);
  const same = Math.abs(original.w * scale - preview.w) <= 2 && Math.abs(original.h * scale - preview.h) <= 2;
  return same ? preview.w / preview.h : original.w / original.h;
}

/** By how much a wheel event zooms. A pinch is followed exactly, but Ctrl with a mouse wheel does not jump. */
export function wheelFactor({ deltaY, deltaMode = 0, ctrlKey = false }) {
  const px = deltaY * [1, LINE_PX, NOTCH_PX][deltaMode];
  const wheel = (Math.abs(px) / NOTCH_PX) * Math.log(NOTCH);
  const pinch = ctrlKey ? Math.min(Math.abs(px) / PINCH_PX, Math.log(NOTCH)) : 0;
  return Math.exp(-Math.sign(px) * Math.max(wheel, pinch));
}

/** ``original``: "none" (there is nothing larger), "idle" (not asked for yet), "loading", "shown" or "failed". */
export const needsOriginal = (view, original) => view.zoom > 1 && original === "idle";

/**
 * The zoom a double click leads to, or null: the original has to come first. ``picture`` is the shown one.
 */
export function doubleClickZoom(view, original, { base, picture, dpr, max }) {
  if (view.zoom > 1) return 1;
  if (original === "idle" || original === "loading") return null;
  const actual = actualSize(base, picture, dpr);
  return Math.min(max, original !== "none" && actual > 1.001 ? actual : SMALL_ZOOM);
}

/** Was the mouse moved so far that the click at the end does not count? */
export function isDrag(dx, dy) {
  return Math.hypot(dx, dy) > DRAG_PX;
}
