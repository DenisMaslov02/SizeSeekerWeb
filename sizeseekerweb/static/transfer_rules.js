// What transfer.js knows about runs, without any page: which text belongs to which code of the
// server (see media_transfer.py), how results are sorted, what may leave the basket, how long it
// still takes. Imports nothing, so that the tests can run it.

export const CONFIRMATION = "LÖSCHEN"; // only to compare with what the user typed, which is what is sent

/** Character by character: no other case, no spaces around it. */
export const isConfirmed = (typed) => typed === CONFIRMATION;

export const isSaved = (file) => file.status === "copied" || file.status === "already_saved";
export const isOver = (run) => ["done", "cancelled", "error"].includes(run.state);
export const isDeleting = (run) => run.deletion?.state === "running";

// ------------------------------------------------------------------ texts for codes
export const PHASES = {
  comparing: "mPhaseComparing",
  copying: "mPhaseCopying",
  verifying: "mPhaseVerifying",
  second_read: "mPhaseSecondRead",
};

export const STATUSES = {
  waiting: "mFileWaiting",
  running: "mFileRunning",
  copied: "mFileCopied",
  already_saved: "mFileSaved",
  skipped: "mFileSkipped",
  failed: "mFileFailed",
  not_processed: "mFileNotProcessed",
};

/** Why a file was not copied. */
export const COPY_REASONS = {
  not_indexed: "mWhyNotIndexed",
  source_disconnected: "mWhySourceGone",
  invalid_name: "mWhyInvalidName",
  not_local: "mWhyNotLocal",
  on_phone: "mWhyTargetOnPhone",
  same_file: "mWhySameFile",
  not_a_file: "mWhyNotAFile",
  file_missing: "mWhyFileMissing",
  file_changed: "mWhyFileChanged",
  source_changed: "mWhySourceChanged",
  source_locked: "mWhySourceLocked",
  read_error: "mWhyReadError",
  device_error: "mWhyDeviceError",
  incomplete_read: "mWhyIncompleteRead",
  target_missing: "mWhyTargetMissing",
  target_not_writable: "mWhyTargetNotWritable",
  insufficient_space: "mWhyNoSpace",
  file_too_large: "mWhyTooLarge",
  path_too_long: "mWhyPathTooLong",
  write_error: "mWhyWriteError",
  verify_error: "mWhyVerifyError",
  mismatch: "mWhyMismatch",
  copy_changed: "mWhyCopyChanged",
  cancelled: "mWhyCancelled",
  log_not_writable: "mWhyNoLog",
  unexpected_error: "mWhyUnexpected",
};

/** Why an original stays, or what is unclear about it. */
export const ORIGINAL_REASONS = {
  ambiguous: "mKeepAmbiguous",
  no_date: "mKeepNoDate",
  empty_file: "mKeepEmpty",
  on_phone: "mKeepOnPhone",
  not_proven: "mKeepNotProven",
  second_read_differs: "mKeepSecondDiffers",
  second_read_failed: "mKeepSecondFailed",
  second_read_cancelled: "mKeepSecondCancelled",
  last_copy: "mKeepLastCopy",
  same_file: "mKeepSameFile",
  no_recycle_bin: "mKeepNoBin",
  recycle_bin_full: "mKeepBinFull",
  recycle_failed: "mKeepBinFailed",
  path_too_long: "mKeepPathTooLong",
  not_in_recycle_bin: "mKeepNotInBin",
  file_missing: "mKeepFileMissing",
  file_changed: "mKeepFileChanged",
  not_a_file: "mKeepNotAFile",
  unknown_type: "mKeepUnknownType",
  not_local: "mKeepNotLocal",
  read_error: "mKeepReadError",
  copy_missing: "mKeepCopyMissing",
  copy_changed: "mKeepCopyChanged",
  copy_unreadable: "mKeepCopyUnreadable",
  copy_lost: "mKeepCopyLost",
  source_disconnected: "mKeepSourceGone",
  device_error: "mKeepDeviceError",
  phone_refuses: "mKeepPhoneRefuses",
  check_failed: "mKeepCheckFailed",
  gone_after_error: "mKeepGoneAfterError",
  cancelled: "mKeepCancelled",
  stopped: "mKeepStopped",
  unexpected_error: "mKeepUnexpected",
};

/** What happened to an original. */
export const ORIGINALS = {
  waiting: "mOrigWaiting",
  deleting: "mOrigDeleting",
  checking: "mOrigChecking",
  recycled: "mOrigRecycled",
  deleted: "mOrigDeleted",
  kept: "mOrigKept",
  still_there: "mOrigStillThere",
  unconfirmed: "mOrigUnconfirmed",
  deleted_permanently: "mOrigPermanently",
};

/** Why a run cannot start; with the folder in question where there is one. */
export const START_ERRORS = {
  nothing_planned: "mStartNothing",
  insufficient_space: "mStartNoSpace",
  target_not_found: "mStartTargetGone",
  target_not_readable: "mStartTargetUnreadable",
  invalid_target: "mStartTargetInvalid",
  not_local: "mStartTargetNotLocal",
  on_phone: "mStartTargetOnPhone",
  run_running: "mStartRunning",
  delete_running: "mStartDeleting",
  log_not_writable: "mStartNoLog",
  basket_not_saved: "mStartNotSaved", // made here, like the next one
  offline: "mConnectionLost",
};

/** Why deleting did not start. */
export const DELETE_ERRORS = {
  unknown_run: "mDelUnknownRun",
  run_running: "mDelRunRunning",
  delete_running: "mDelRunning",
  wrong_mode: "mDelWrongMode",
  run_not_done: "mDelNotDone",
  delete_stopped: "mDelStopped",
  not_deletable: "mDelNotDeletable",
  already_tried: "mDelAlreadyTried",
  invalid_request: "mDelInvalid",
  not_confirmed: "mDelNotConfirmed",
  log_not_writable: "mDelNoLog",
  offline: "mConnectionLost",
};

/** Why a run ended early. */
export const RUN_ERRORS = { log_not_writable: "mRunNoLog", unexpected_error: "mRunUnexpected" };

/** Why deleting ended early. */
export const DELETION_ERRORS = {
  log_not_writable: "mDeletionNoLog",
  deleted_permanently: "mDeletionPermanently",
  copy_lost: "mDeletionCopyLost",
  unexpected_error: "mDeletionUnexpected",
};

/** The key of the text for ``code``, null if the server knows more codes than this page. */
export function textKey(texts, code) {
  return Object.hasOwn(texts, code ?? "") ? texts[code] : null;
}

// ------------------------------------------------------------------ progress
const PARTS = { comparing: 0, copying: 0, verifying: 1, second_read: 2 }; // which of the reads of a file it is

/** How far the current file of a run is, over everything that is done with it. */
export function filePercent(current, file, mode) {
  const reads = mode === "move" && file?.source_type === "mtp" ? 3 : 2;
  if (!(current.phase in PARTS)) return 0;
  return (100 * (PARTS[current.phase] + phasePart(current))) / reads;
}

/** 0 to 1 */
export function phasePart(current) {
  return current.size ? Math.min(1, current.bytes / current.size) : 1;
}

/** Of the whole run. Full only when it is over. */
export function runPercent(run) {
  const percent = run.bytes ? (100 * run.bytes_done) / run.bytes : (100 * run.files_done) / Math.max(1, run.files);
  return isOver(run) ? percent : Math.min(99, percent);
}

const WINDOW_S = 45; // the speed is the one of so many seconds
const ENOUGH_S = 10; // nothing is said before
const FILE_COST = 1024 * 1024; // bytes that take about as long as everything else that is done for a file

/** The remaining time from the speed measured in this run. */
export class RemainingTime {
  #samples = []; // [seconds, work done]
  #leaps = null; // files that ended without being read: the progress made a leap
  #shown = false;

  add(now, run) {
    const leaps = run.counts.skipped + run.counts.failed;
    const done = run.bytes_done + FILE_COST * run.files_done;
    const last = this.#samples.at(-1);
    if (leaps !== this.#leaps || (last && (now - last[0] > ENOUGH_S || done < last[1]))) {
      this.#samples = []; // also after a pause, e.g. of a sleeping PC
      this.#shown = false;
    }
    this.#leaps = leaps;
    this.#samples.push([now, done]);
    while (now - this.#samples[0][0] > WINDOW_S) this.#samples.shift();
  }

  /** Seconds for the rest of ``run``, null as long as the speed is not known or changes too much. */
  seconds(run) {
    const last = this.#samples.at(-1);
    const first = this.#samples[0];
    if (!last || last[0] - first[0] < ENOUGH_S) return null;
    const middle = this.#samples.find(([time]) => time >= (first[0] + last[0]) / 2);
    const speed = (from, to) => (to[1] - from[1]) / (to[0] - from[0] || 1);
    const [before, after, all] = [speed(first, middle), speed(middle, last), speed(first, last)];
    const steady = Math.min(before, after) > 0 && Math.max(before, after) / Math.min(before, after) < (this.#shown ? 4 : 1.6);
    this.#shown = steady;
    return steady ? (run.bytes - run.bytes_done + FILE_COST * (run.files - run.files_done)) / all : null;
  }
}

// ------------------------------------------------------------------ results
/** Can the user still decide about the original of this file? */
const undecided = (file) => !file.original || (file.original === "kept" && file.original_reason === "cancelled");

// An original was to be deleted and stayed, but there is nothing wrong with it or its copy.
const HARMLESS = ["cancelled", "phone_refuses", "source_disconnected", "device_error", "no_recycle_bin", "recycle_bin_full", "path_too_long"];

/**
 * The files of a finished run in groups, problems first: [{ key, problem, files: [{ file, reason }] }], without
 * empty groups. ``reason``: a code of COPY_REASONS or ORIGINAL_REASONS (``original``: of the latter), or null.
 * A file can be in two groups, one about its copy and one about its original, but never in two about the same.
 *
 * ``asking``: step 2 is open, nothing is said about originals without a decision. ``kept``: the decision was to keep
 * them. ``refused``: number of a file -> why its original was not offered for deleting.
 */
export function resultGroups(run, files, { asking = false, kept = false, refused = new Map() } = {}) {
  const groups = new Map([
    ["deleted_permanently", true], ["copy_lost", true], ["unconfirmed", true], ["still_there", true],
    ["failed", true], ["skipped", true], ["stays", true], ["not_processed", true],
    ["deleted", false], ["recycled", false], ["kept", false], ["copied", false], ["already_saved", false],
  ].map(([key, problem]) => [key, { key, problem, original: false, files: [] }]));
  const put = (key, file, reason, original) => {
    if (!groups.has(key)) groups.set(key, { key, problem: true, original, files: [] }); // a status this page does not know
    const group = groups.get(key);
    group.original = original;
    group.files.push({ file, reason: reason ?? null });
  };
  for (const file of files) {
    put(file.status, file, isSaved(file) ? null : file.reason, false);
    if (run.mode !== "move" || run.state !== "done" || !isSaved(file)) continue;
    if (["deleted", "recycled"].includes(file.original) && file.original_reason === "copy_lost") put("copy_lost", file, "copy_lost", true);
    else if (!undecided(file)) put(file.original === "kept" ? "stays" : file.original, file, file.original_reason, true);
    else if (!asking) {
      const reason = file.reason ?? refused.get(file.nr);
      put(kept && !reason ? "kept" : "stays", file, reason, true);
    }
  }
  return [...groups.values()].filter((group) => group.files.length);
}

/**
 * The files that are done with, so that they can leave the basket. Moving: those whose original is certainly
 * gone; if the user wants to keep the originals (``kept``), also the saved ones nothing happened to.
 */
export function finishedFiles(run, files, kept) {
  return files.filter((file) => {
    if (!isSaved(file)) return false;
    if (run.mode !== "move") return true;
    if (run.state !== "done") return false;
    if (["deleted", "recycled"].includes(file.original)) return !file.original_reason;
    if (!kept || file.reason === "second_read_differs") return false; // which of the two contents is right?
    return !file.original || (file.original === "kept" && HARMLESS.includes(file.original_reason));
  });
}

/** Changes when other originals would be deleted, or others not. */
export function previewKey(preview) {
  return JSON.stringify([preview.run, preview.sources.map((s) => [s.source, s.how, s.bytes, s.numbers]), preview.refused.map((f) => [f.nr, f.reason])]);
}
