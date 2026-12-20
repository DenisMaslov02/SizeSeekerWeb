// What player.js and media.js decide about watching videos, without any page: what to do about the
// job of the server, what the buttons say, and why a video does not play. Imports nothing, so that
// the tests can run it.

const isOver = (job) => ["done", "cancelled", "error"].includes(job.state);

/**
 * What the details of the video ``source`` + ``path`` do about the ``job`` of the server.
 * ``wish`` is what the user asked for while the video was still on the phone: "play", "open" or null.
 *
 * ``show``: "progress" | "frames" (ask for the stills) | "cancelled" | "stopped" (cancelled, but the video is there)
 * | "video_failed" | "frames_failed"; ``fulfil``: the wish can come true now, whatever became of the stills;
 * ``over``: nothing more to wait for.
 */
export function jobStep(job, { source, path }, wish) {
  if (!job || job.source !== source || job.path !== path) return { show: "frames", fulfil: false, over: true };
  const fulfil = Boolean(wish && job.playable);
  if (!isOver(job)) return { show: "progress", fulfil, over: false };
  const show = {
    done: "frames",
    cancelled: job.playable ? "stopped" : "cancelled",
    error: job.play && !job.playable ? "video_failed" : "frames_failed",
  }[job.state];
  return { show, fulfil, over: true };
}

const WAITING = { play: "mPlayWaiting", open: "mOpenWaiting" };

/**
 * Can the buttons be used, and what is written below them? ``info`` is the last answer of GET /play, ``code`` its
 * error code instead, ``job`` the job for this video if one is going on. ``note`` is the key of a text,
 * "error" for the text of the error, or null.
 */
export function buttonState({ info = null, code = null, job = null, wish = null }) {
  if (wish) return { usable: true, note: WAITING[wish] };
  if (code && code !== "offline") return { usable: false, note: "error" }; // offline: the app, not the source
  const coming = job?.play && !isOver(job); // the progress is shown already
  return { usable: true, note: info?.needs_transfer && !coming ? "mPlayTransfer" : null };
}

const NETWORK_ERROR = 2; // MediaError.MEDIA_ERR_NETWORK: it did play, then nothing more came

/**
 * Why a video does not play. The browser blames the format for everything that is not a video, also for an error
 * of the server: ``info`` and ``code`` are what GET /play said afterwards. ``text`` is the key of a text or
 * "error" for the one of the error; ``elsewhere``: another program may be able to play it.
 */
export function playbackProblem({ mediaError = null, info = null, code = null }) {
  if (code) return { text: "error", elsewhere: false };
  if (!info?.ready) return { text: "mNotTransferred", elsewhere: false };
  return { text: mediaError === NETWORK_ERROR ? "mPlayBroken" : "mPlayUnsupported", elsewhere: true };
}
