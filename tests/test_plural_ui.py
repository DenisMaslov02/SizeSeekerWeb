"""Texts with a number say one and more right, in German and English: "1 Datei", "2 Dateien", "0 Dateien".

``{name|one|other}`` in a text of i18n.js is the word for one or for more (or none) of what ``name`` counts. The page
hands over the numbers themselves, beside what it shows of them ("1.234"), so the choice never rests on a text.
"""

import json
import re

from sizeseekerweb.app import STATIC_DIR

from .test_layout_ui import function as media_function
from .test_layout_ui import js
from .test_phone_scan_ui import PLACES
from .test_start_ui import APP_JS, function
from .test_ui_texts import I18N_JS

SCRIPTS = {path.name: path.read_text(encoding="utf-8") for path in sorted(STATIC_DIR.glob("*.js")) if path.name != "i18n.js"}
CHOICE = re.compile(r"\{(\w+)\|[^{}|]*\|[^{}|]*\}")
PLACEHOLDER = re.compile(r"\{\w+\}")
I18N = f"""
    globalThis.document = {{ documentElement: {{}} }}; // for setLang
    {I18N_JS}
"""


def all_texts() -> dict[str, list[str]]:
    """Key -> [German, English]."""
    found: dict[str, list[str]] = {}
    for key, text in re.findall(r'^    (\w+): "(.+)",$', I18N_JS, re.MULTILINE):
        found.setdefault(key, []).append(text)
    assert all(len(both) == 2 for both in found.values())
    return found


TEXTS = all_texts()

# Every text with a number, row by row for each of its numbers: (key, the number, German at 1, German at more, English
# at 1, English at more). "#" stands for the number, the other numbers of the text are 3.
COUNTED = [
    ("summary", "files", "5 MB · # Datei · 3 Ordner", "5 MB · # Dateien · 3 Ordner", "5 MB · # file · 3 folders", "5 MB · # files · 3 folders"),
    ("summary", "dirs", "5 MB · 3 Dateien · # Ordner", "5 MB · 3 Dateien · # Ordner", "5 MB · 3 files · # folder", "5 MB · 3 files · # folders"),
    ("unreadable", "count", "# Ordner konnte nicht gelesen werden (fehlende Berechtigung). Seine Größe fehlt in der Summe.",
     "# Ordner konnten nicht gelesen werden (fehlende Berechtigung). Ihre Größe fehlt in der Summe.",
     "# folder could not be read (missing permission). Its size is not included.",
     "# folders could not be read (missing permission). Their size is not included."),
    ("others", "count", "Weitere (#)", "Weitere (#)", "Others (#)", "Others (#)"),
    ("phoneUnreadable", "count", "# Ordner konnte nicht gelesen werden (vom Handy gesperrt oder Lesefehler). Seine Größe fehlt in der Summe.",
     "# Ordner konnten nicht gelesen werden (vom Handy gesperrt oder Lesefehler). Ihre Größe fehlt in der Summe.",
     "# folder could not be read (locked by the phone or a read error). Its size is not included.",
     "# folders could not be read (locked by the phone or a read error). Their size is not included."),
    ("entries", "count", "# Eintrag", "# Einträge", "# entry", "# entries"),
    ("indexInfo", "entries", "Index: # Eintrag auf C: · Stand: T", "Index: # Einträge auf C: · Stand: T",
     "Index: # entry on C: · Built: T", "Index: # entries on C: · Built: T"),
    ("indexRunning", "entries", "Indexiere C: … # Eintrag, 3 Ordner · E", "Indexiere C: … # Einträge, 3 Ordner · E",
     "Indexing C: … # entry, 3 folders · E", "Indexing C: … # entries, 3 folders · E"),
    ("indexRunning", "dirs", "Indexiere C: … 3 Einträge, # Ordner · E", "Indexiere C: … 3 Einträge, # Ordner · E",
     "Indexing C: … 3 entries, # folder · E", "Indexing C: … 3 entries, # folders · E"),
    ("indexErrors", "count", "# Ordner ohne Leserechte wurde übersprungen.", "# Ordner ohne Leserechte wurden übersprungen.",
     "# folder without read permission was skipped.", "# folders without read permission were skipped."),
    ("results", "count", "# Treffer", "# Treffer", "# result", "# results"),
    ("resultsMore", "count", "Mehr als # Treffer – gib mehr vom Namen ein, um sie einzugrenzen.",
     "Mehr als # Treffer – gib mehr vom Namen ein, um sie einzugrenzen.",
     "More than # result – type more of the name to narrow them down.", "More than # results – type more of the name to narrow them down."),
    ("scanAllRunning", "pos", "Scanne D: (# von 3) … 3 Ordner, 5 MB · E", "Scanne D: (# von 3) … 3 Ordner, 5 MB · E",
     "Scanning D: (# of 3) … 3 folders, 5 MB · E", "Scanning D: (# of 3) … 3 folders, 5 MB · E"),
    ("scanAllRunning", "total", "Scanne D: (3 von #) … 3 Ordner, 5 MB · E", "Scanne D: (3 von #) … 3 Ordner, 5 MB · E",
     "Scanning D: (3 of #) … 3 folders, 5 MB · E", "Scanning D: (3 of #) … 3 folders, 5 MB · E"),
    ("scanAllRunning", "dirs", "Scanne D: (3 von 3) … # Ordner, 5 MB · E", "Scanne D: (3 von 3) … # Ordner, 5 MB · E",
     "Scanning D: (3 of 3) … # folder, 5 MB · E", "Scanning D: (3 of 3) … # folders, 5 MB · E"),
    ("dupFound", "groups", "W doppelt belegt in # Gruppe.", "W doppelt belegt in # Gruppen.", "W used twice in # group.", "W used twice in # groups."),
    ("dupGroupDir", "entries", "Ordner · # Eintrag · je 5 MB", "Ordner · # Einträge · je 5 MB", "Folder · # entry · 5 MB each", "Folder · # entries · 5 MB each"),
    ("dupCopies", "count", "# Kopie", "# Kopien", "# copy", "# copies"),
    ("dupMatching", "count", "# Gruppe", "# Gruppen", "# group", "# groups"),
    ("mIndexInfo", "files", "Index: # Datei · Stand T", "Index: # Dateien · Stand T", "Index: # file · built T", "Index: # files · built T"),
    ("mIndexShort", "files", "# Datei · T", "# Dateien · T", "# file · T", "# files · T"),
    ("mIndexProgress", "folders", "# Ordner · 3 Dateien · 5 MB · E", "# Ordner · 3 Dateien · 5 MB · E",
     "# folder · 3 files · 5 MB · E", "# folders · 3 files · 5 MB · E"),
    ("mIndexProgress", "files", "3 Ordner · # Datei · 5 MB · E", "3 Ordner · # Dateien · 5 MB · E",
     "3 folders · # file · 5 MB · E", "3 folders · # files · 5 MB · E"),
    ("mIndexDone", "files", "Indexiert: # Datei in 3 Ordnern (E).", "Indexiert: # Dateien in 3 Ordnern (E).",
     "Indexed: # file in 3 folders (E).", "Indexed: # files in 3 folders (E)."),
    ("mIndexDone", "folders", "Indexiert: 3 Dateien in # Ordner (E).", "Indexiert: 3 Dateien in # Ordnern (E).",
     "Indexed: 3 files in # folder (E).", "Indexed: 3 files in # folders (E)."),
    ("mIndexErrors", "count", "# Ordner konnte nicht gelesen werden.", "# Ordner konnten nicht gelesen werden.",
     "# folder could not be read.", "# folders could not be read."),
    ("mPreviewsCount", "done", "# von 3", "# von 3", "# of 3", "# of 3"),
    ("mPreviewsCount", "total", "3 von #", "3 von #", "3 of #", "3 of #"),
    ("mPreviewsBoth", "done", "Kacheln #/3 · Standbilder 3/3", "Kacheln #/3 · Standbilder 3/3", "tiles #/3 · stills 3/3", "tiles #/3 · stills 3/3"),
    ("mPreviewsBoth", "total", "Kacheln 3/# · Standbilder 3/3", "Kacheln 3/# · Standbilder 3/3", "tiles 3/# · stills 3/3", "tiles 3/# · stills 3/3"),
    ("mPreviewsBoth", "stills", "Kacheln 3/3 · Standbilder #/3", "Kacheln 3/3 · Standbilder #/3", "tiles 3/3 · stills #/3", "tiles 3/3 · stills #/3"),
    ("mPreviewsBoth", "stillsTotal", "Kacheln 3/3 · Standbilder 3/#", "Kacheln 3/3 · Standbilder 3/#", "tiles 3/3 · stills 3/#", "tiles 3/3 · stills 3/#"),
    ("mPreviewsQueued", "count", "Danach noch # weitere Quelle.", "Danach noch # weitere Quellen.", "Then # more source.", "Then # more sources."),
    ("mPreviewsIncomplete", "count",
     "Vorschauen für N nicht vollständig: K. Bei # Video haben die Standbilder diesmal nicht geklappt. Sie entstehen beim Ansehen oder mit „Vorschauen fortsetzen“.",
     "Vorschauen für N nicht vollständig: K. Bei # Videos haben die Standbilder diesmal nicht geklappt. Sie entstehen beim Ansehen oder mit „Vorschauen fortsetzen“.",
     'Previews for N not complete: K. The stills of # video did not work out this time. They are made when you look at them or with "Continue previews".',
     'Previews for N not complete: K. The stills of # videos did not work out this time. They are made when you look at them or with "Continue previews".'),
    ("mPreviewsNone", "count", "Dateien, für die keine Vorschau möglich ist: #.", "Dateien, für die keine Vorschau möglich ist: #.",
     "Files without a possible preview: #.", "Files without a possible preview: #."),
    ("mStillsNone", "count", "Videos, aus denen keine Standbilder möglich sind: #.", "Videos, aus denen keine Standbilder möglich sind: #.",
     "Videos without possible stills: #.", "Videos without possible stills: #."),
    ("mCache", "files", "Vorschau-Cache: 5 MB (# Datei)", "Vorschau-Cache: 5 MB (# Dateien)", "Preview cache: 5 MB (# file)", "Preview cache: 5 MB (# files)"),
    ("mAddedVideos", "count", "# Video in den Korb gelegt.", "# Videos in den Korb gelegt.", "# video added to the basket.", "# videos added to the basket."),
    ("mFolderStats", "files", "# Datei · 5 MB", "# Dateien · 5 MB", "# file · 5 MB", "# files · 5 MB"),
    ("mFolderTotal", "files", "mit Unterordnern # Datei · 5 MB", "mit Unterordnern # Dateien · 5 MB", "with subfolders # file · 5 MB", "with subfolders # files · 5 MB"),
    ("mMediaCount", "count", "# Medium", "# Medien", "# media file", "# media files"),
    ("mPart", "part", "Teil #/3", "Teil #/3", "part #/3", "part #/3"),
    ("mPart", "parts", "Teil 3/#", "Teil 3/#", "part 3/#", "part 3/#"),
    ("mParts", "count", "# Teil", "# Teile", "# part", "# parts"),
    ("mFrameOf", "n", "Standbild # von 3", "Standbild # von 3", "Still # of 3", "Still # of 3"),
    ("mFrameOf", "count", "Standbild 3 von #", "Standbild 3 von #", "Still 3 of #", "Still 3 of #"),
    ("mBasketCount", "count", "# im Korb", "# im Korb", "# in the basket", "# in the basket"),
    ("mBasketSum", "count", "# Datei · 5 MB", "# Dateien · 5 MB", "# file · 5 MB", "# files · 5 MB"),
    ("mBasketClearConfirm", "count",
     "Den # Eintrag aus dem Korb nehmen?\nAuch seine Zuordnung zu einem Zielordner wird vergessen. Die Datei selbst bleibt unverändert.",
     "Alle # Einträge aus dem Korb nehmen?\nAuch ihre Zuordnungen zu Zielordnern werden vergessen. Die Dateien selbst bleiben unverändert.",
     "Take the # entry out of the basket?\nIts target folder is forgotten, too. The file itself stays unchanged.",
     "Take all # entries out of the basket?\nTheir target folders are forgotten, too. The files themselves stay unchanged."),
    ("mPlanFull", "count", "Der Korb ist voll: Es passt höchstens # Datei hinein. Die letzte Änderung wurde verworfen.",
     "Der Korb ist voll: Es passen höchstens # Dateien hinein. Die letzte Änderung wurde verworfen.",
     "The basket is full: it holds at most # file. The last change was discarded.",
     "The basket is full: it holds at most # files. The last change was discarded."),
    ("mStepAssigned", "done", "# von 3 Dateien hat ein Ziel", "# von 3 Dateien haben ein Ziel", "# of 3 files has a target", "# of 3 files have a target"),
    ("mStepAssigned", "total", "3 von # Datei haben ein Ziel", "3 von # Dateien haben ein Ziel", "3 of # file have a target", "3 of # files have a target"),
    ("mDistExpandLabel", "count", "Sammelkorb aufklappen, # Datei ohne Ziel", "Sammelkorb aufklappen, # Dateien ohne Ziel",
     "Expand the basket, # file without a target", "Expand the basket, # files without a target"),
    ("mDistPicked", "count", "F ausgewählt. Jetzt beim Zielordner auf „Hierher“ klicken oder dorthin ziehen.",
     "F ausgewählt. Jetzt beim Zielordner auf „Hierher“ klicken oder dorthin ziehen.",
     'F selected. Now click "Here" at the target folder or drag it there.', 'F selected. Now click "Here" at the target folder or drag them there.'),
    ("mDistPickedShort", "count", "# gewählt", "# gewählt", "# selected", "# selected"),
    ("mDistOpen", "count", "Noch ohne Ziel (#)", "Noch ohne Ziel (#)", "Without a target (#)", "Without a target (#)"),
    ("mDistDone", "count", "Zugeordnet (#)", "Zugeordnet (#)", "Assigned (#)", "Assigned (#)"),
    ("mDistHere", "count", "Hierher (#)", "Hierher (#)", "Here (#)", "Here (#)"),
    ("mDistPlanned", "count", "# geplant", "# geplant", "# planned", "# planned"),
    ("mDistExisting", "count", "# vorhanden (5 MB)", "# vorhanden (5 MB)", "# present (5 MB)", "# present (5 MB)"),
    ("mDistSubCount", "count", "# Unterordner", "# Unterordner", "# subfolder", "# subfolders"),
    ("mDistNewCount", "count", "# neu geplant (+5 MB)", "# neu geplant (+5 MB)", "# newly planned (+5 MB)", "# newly planned (+5 MB)"),
    ("mDistTruncated", "count", "Es wird nur die erste # Datei gezeigt.", "Es werden nur die ersten # Dateien gezeigt.",
     "Only the first # file is shown.", "Only the first # files are shown."),
    ("mFolderRenamedMany", "count", "Der Ordner heißt jetzt N. # geplante Datei ist mitgewandert.", "Der Ordner heißt jetzt N. # geplante Dateien sind mitgewandert.",
     "The folder is now called N. # planned file moved along.", "The folder is now called N. # planned files moved along."),
    ("mOverNoTarget", "n", "F hat noch kein Ziel.", "F haben noch kein Ziel.", "F has no target yet.", "F have no target yet."),
    ("mOverCompared", "count",
     "# Datei liegt vermutlich schon im Zielordner. Sie wird verglichen und braucht keinen Platz, wenn der Inhalt gleich ist.",
     "# Dateien liegen vermutlich schon im Zielordner. Sie werden verglichen und brauchen keinen Platz, wenn der Inhalt gleich ist.",
     "# file is probably in the target folder already. It is compared and needs no space if its content is the same.",
     "# files are probably in the target folder already. They are compared and need no space if their content is the same."),
    ("mSkippedBefore", "count", "# Datei wird übersprungen und bleibt im Korb:", "# Dateien werden übersprungen und bleiben im Korb:",
     "# file will be skipped and stays in the basket:", "# files will be skipped and stay in the basket:"),
    ("mBadgeDeleting", "done", "löscht · #/3", "löscht · #/3", "deleting · #/3", "deleting · #/3"),
    ("mBadgeDeleting", "total", "löscht · 3/#", "löscht · 3/#", "deleting · 3/#", "deleting · 3/#"),
    ("mRunningTotal", "done", "# von 3 Dateien · 50 %", "# von 3 Dateien · 50 %", "# of 3 files · 50 %", "# of 3 files · 50 %"),
    ("mRunningTotal", "total", "3 von # Datei · 50 %", "3 von # Dateien · 50 %", "3 of # file · 50 %", "3 of # files · 50 %"),
    ("mLeftMinutes", "minutes", "Noch etwa # Minute", "Noch etwa # Minuten", "About # minute left", "About # minutes left"),
    ("mLeftHours", "hours", "Noch etwa # Std. 3 Min.", "Noch etwa # Std. 3 Min.", "About # h 3 min left", "About # h 3 min left"),
    ("mLeftHours", "minutes", "Noch etwa 3 Std. # Min.", "Noch etwa 3 Std. # Min.", "About 3 h # min left", "About 3 h # min left"),
    ("mGroupDone", "done", "# von 3 fertig", "# von 3 fertig", "# of 3 done", "# of 3 done"),
    ("mGroupDone", "total", "3 von # fertig", "3 von # fertig", "3 of # done", "3 of # done"),
    ("mProblems", "count", "# Problem", "# Probleme", "# problem", "# problems"),
    ("mCountCopied", "count", "# kopiert", "# kopiert", "# copied", "# copied"),
    ("mCountSaved", "count", "# schon gesichert", "# schon gesichert", "# saved before", "# saved before"),
    ("mCountSkipped", "count", "# übersprungen", "# übersprungen", "# skipped", "# skipped"),
    ("mCountFailed", "count", "# fehlgeschlagen", "# fehlgeschlagen", "# failed", "# failed"),
    ("mShowMore", "count", "Weitere # anzeigen (noch 3)", "Weitere # anzeigen (noch 3)", "Show # more (3 left)", "Show # more (3 left)"),
    ("mShowMore", "left", "Weitere 3 anzeigen (noch #)", "Weitere 3 anzeigen (noch #)", "Show 3 more (# left)", "Show 3 more (# left)"),
    ("mOriginals", "count", "# Original · 5 MB", "# Originale · 5 MB", "# original · 5 MB", "# originals · 5 MB"),
    ("mDelIntro", "n", "Dieses Original hat eine geprüfte Kopie und kann gelöscht werden: O",
     "Diese Originale haben eine geprüfte Kopie und können gelöscht werden: O",
     "This original has a checked copy and can be deleted: O", "These originals have a checked copy and can be deleted: O"),
    ("mDelStaying", "count", "# Datei wird nicht gelöscht", "# Dateien werden nicht gelöscht", "# file will not be deleted", "# files will not be deleted"),
    ("mDelButton", "count", "# Original löschen", "# Originale löschen", "Delete # original", "Delete # originals"),
    ("mDeletingTotal", "done", "# von 3 Originalen bearbeitet", "# von 3 Originalen bearbeitet", "# of 3 originals handled", "# of 3 originals handled"),
    ("mDeletingTotal", "total", "3 von # Original bearbeitet", "3 von # Originalen bearbeitet", "3 of # original handled", "3 of # originals handled"),
    ("mCountDeleted", "count", "# gelöscht", "# gelöscht", "# deleted", "# deleted"),
    ("mCountRecycled", "count", "# im Papierkorb", "# im Papierkorb", "# in the recycle bin", "# in the recycle bin"),
    ("mCountUnconfirmed", "count", "# unklar", "# unklar", "# unclear", "# unclear"),
    ("mCountStillThere", "count", "# noch da", "# noch da", "# still there", "# still there"),
    ("mCountKept", "count", "# behalten", "# behalten", "# kept", "# kept"),
    ("mRemoveHint", "count", "Das betrifft # Eintrag im Korb. An der Datei selbst ändert es nichts. Alles andere bleibt im Korb.",
     "Das betrifft # Einträge im Korb. An den Dateien selbst ändert es nichts. Alles andere bleibt im Korb.",
     "This concerns # entry of the basket. The file itself does not change. Everything else stays in the basket.",
     "This concerns # entries of the basket. The files themselves do not change. Everything else stays in the basket."),
    ("mRemovedMany", "count", "# Eintrag aus dem Korb entfernt.", "# Einträge aus dem Korb entfernt.", "# entry removed from the basket.", "# entries removed from the basket."),
]
# Texts of their own for one, chosen where they are used (as before): the key for more -> the one for one.
ONE = {"mMediaCount": "mMediaCountOne", "mBasketSum": "mBasketSumOne", "mDistSubCount": "mDistSubCountOne",
       "mFolderRenamedMany": "mFolderRenamedOne", "mOverNoTarget": "mOverNoTargetOne", "mOverCompared": "mOverComparedOne",
       "mSkippedBefore": "mSkippedBeforeOne", "mLeftMinutes": "mLeftMinute", "mProblems": "mProblemsOne", "mOriginals": "mOriginalsOne",
       "mDelIntro": "mDelIntroOne", "mDelStaying": "mDelStayingOne", "mDelButton": "mDelButtonOne", "mRemoveHint": "mRemoveHintOne",
       "mRemovedMany": "mRemovedOne"}
# What the other placeholders of these texts show.
SHOWN = {"size": "5 MB", "time": "T", "elapsed": "E", "name": "N", "roots": "C:", "drive": "D:", "percent": "50 %", "counts": "K",
         "files": "F", "originals": "O", "wasted": "W"}
# The number is always the same: never 1.
FIXED = {"dupTruncated": 't("dupTruncated", { count: formatNumber(5000) })'}
# Texts whose placeholders count nothing.
NOT_COUNTED = {
    # sizes, shares, times
    "free", "used", "phoneHiddenNote", "dupAnalyzing", "dupNone", "dupIntro", "dupGroupFile", "dupWasted", "dupVerifying", "mDistFree",
    "mFramesTransfer", "mFramesTransferring", "mPlayTransfer", "mStartNoSpace", "mBadgeRunning", "mPhaseComparing", "mPhaseCopying",
    "mPhaseVerifying", "mPhaseSecondRead", "scannedAt", "phoneOffline", "phoneOfflineCard", "mIndexedAt", "mResultCopy", "mResultAsking",
    "mResultKept", "mResultMove",
    # names, paths, drives, messages, codes, reasons
    "crumbsHidden", "scanning", "scanningOther", "scanFailed", "error", "indexNone", "indexFailed", "scanAllHint", "scanAllDone",
    "scanAllFailed", "verFailed", "mIndexRunning", "mPreviewsFor", "mTreeExpand", "mTreeCollapse", "mRemoveFolder", "mRemoveConfirm",
    "mRemoveNotAllowed", "mSchemeManual", "mOpenDetails", "mFrameZoom", "mFramesFailed", "mVideoFailed", "mBasketRemove", "mPlanLoadFailed",
    "mPlanSaveFailed", "mPlanRefused", "mDistPick", "mDistBackLabel", "mDistLook", "mFolderNewIn", "mFolderCreated", "mFolderRenameOf",
    "mFolderRenameName", "mFolderRenamed", "mFolderRenamedNotSaved", "mStartTargetGone", "mStartTargetUnreadable", "mStartTargetInvalid",
    "mStartTargetNotLocal", "mStartTargetOnPhone", "mOriginalStays", "mWhyUnknown", "mDelRecycle",
    "mRecording",  # the number of a recording is its name, "Aufnahme 0001"
    # a text that counts itself ("1 Datei · 5 MB", "2 Medien", "3 von 4") fills the placeholder
    "mAtLeast", "mDistAssigned", "mDistHereLabel", "mDistHereBig", "mOverSum", "mStartFacts", "mPreviewsRunning", "mPreviewsDone",
    "mPreviewsStopped", "mPreviewsCancelled", "mPreviewsFailed",
}


def numbers_of(key: str) -> list[str]:
    return list(dict.fromkeys(name for row_key, name, *_ in COUNTED if row_key == key))


def test_every_text_with_a_placeholder_is_sorted_in():
    with_placeholder = {key for key, both in TEXTS.items() if any(PLACEHOLDER.search(text) or CHOICE.search(text) for text in both)}
    counted = {key for key, *_ in COUNTED}
    assert counted.isdisjoint(NOT_COUNTED) and counted.isdisjoint(FIXED) and NOT_COUNTED.isdisjoint(FIXED)
    assert with_placeholder - set(ONE.values()) == counted | NOT_COUNTED | set(FIXED), "a new text with a number? it belongs in COUNTED"
    assert set(ONE) <= counted and all(one in TEXTS for one in ONE.values())
    for key, call in FIXED.items():
        assert sum(script.count(f'"{key}"') for script in SCRIPTS.values()) == 1 and call in SCRIPTS["app.js"]


def test_one_and_more_in_german_and_english():
    rows = [[key, ONE.get(key, key), numbers_of(key), name, {k: v for k, v in SHOWN.items() if k not in numbers_of(key)}]
            for key, name, *_ in COUNTED]
    said = js(f"""{I18N}
        const rows = {json.dumps(rows)}, said = {{}};
        for (const lang of ["de", "en"]) {{
          setLang(lang);
          said[lang] = rows.map(([key, one, numbers, varied, shown]) => [0, 1, 2].map((n) => {{
            const counts = Object.fromEntries(numbers.map((name) => [name, name === varied ? n : 3]));
            const vars = {{ ...shown, ...Object.fromEntries(numbers.map((name) => [name, formatNumber(counts[name])])) }};
            return t(n === 1 ? one : key, vars, counts);
          }}));
        }}
        done(said);""")
    wrong = []
    for i, (key, name, de_one, de_more, en_one, en_more) in enumerate(COUNTED):
        for lang, one, more in (("de", de_one, de_more), ("en", en_one, en_more)):
            for n, got in zip((0, 1, 2), said[lang][i]):
                wanted = (one if n == 1 else more).replace("#", str(n))
                if got != wanted:
                    wrong.append(f"{key} ({name}={n}, {lang}): {got!r}, not {wanted!r}")
    assert wrong == []


def test_the_number_decides_and_not_what_is_shown_of_it():
    said = js(f"""{I18N}
        setLang("de");
        done([
          t("mFolderStats", {{ files: "1", size: "S" }}, {{ files: 2 }}),
          t("mFolderStats", {{ files: "eins", size: "S" }}, {{ files: 1 }}),
          t("mFolderStats", {{ files: "1.000", size: "S" }}, {{ files: 1000 }}),
          t("mFolderStats", {{ files: "1", size: "S" }}),  // without the number: more, as up to 1.3.0
          t("mDistPick", {{ name: "{{count|a|b}} {{name}}" }}, {{ count: 1 }}),  // a name is never read as a text
          t("mIndexDone", {{ files: "1", folders: "3", elapsed: "E" }}, {{ files: 1, folders: 3 }}),
        ]);""")
    assert said == ["1 Dateien · S", "eins Datei · S", "1.000 Dateien · S", "1 Dateien · S", "Auswählen: {count|a|b} {name}",
                    "Indexiert: 1 Datei in 3 Ordnern (E)."]


def t_calls(script: str):
    """The arguments of every call ``t(...)`` in a script, as source text."""
    for match in re.finditer(r"(?<![\w.$])t\(", script):
        args, depth, i, begin = [], 0, match.end(), match.end()
        while i < len(script):
            c = script[i]
            if c in "\"'`":
                i += 1
                while i < len(script) and script[i] != c:
                    i += 2 if script[i] == "\\" else 1
            elif script.startswith("//", i):
                end = script.find("\n", i)
                i = len(script) if end < 0 else end
            elif c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif c == "," and depth == 0:
                args.append(script[begin:i])
                begin = i + 1
            i += 1
        args.append(script[begin:i])
        yield [arg.strip() for arg in args if arg.strip()]


# Texts with a choice that are not named in the call itself: key -> how the call begins.
INDIRECT = {"unreadable": "t(place.texts.unreadable, ", "phoneUnreadable": "t(place.texts.unreadable, ", "mPreviewsIncomplete": "note = t(key, "}


def test_every_call_of_a_text_with_a_choice_hands_over_its_numbers():
    choosing = {key: set(CHOICE.findall(" ".join(both))) for key, both in TEXTS.items() if CHOICE.search(" ".join(both))}
    assert len(choosing) > 30
    calls = [(name, args) for name, script in SCRIPTS.items() for args in t_calls(script)]
    seen = set()
    for key, numbers in choosing.items():
        if key in INDIRECT:
            [(name, script)] = [(name, script) for name, script in SCRIPTS.items() if INDIRECT[key] in script]
            assert script.count(INDIRECT[key]) == 1
            start = script.index(INDIRECT[key]) + INDIRECT[key].index("t(") + 2
            found = [next(t_calls(f"t({script[start:]}"))]
        else:
            found = [args for name, args in calls if args and key in re.findall(r'"(\w+)"', args[0])]
        assert found, f"{key}: no call found"
        for args in found:
            assert len(args) == 3 and all(re.search(rf"\b{number}\b", args[2]) for number in numbers), (key, args)
        seen.add(key)
    assert seen == choosing.keys()


# ---------------------------------------------------------------- where the page says it
def test_the_head_of_a_media_folder_says_one_file():
    """ "1 Dateien" stood in the head of a folder of the gallery."""
    heads = js(f"""{I18N}
        const el = (tag, attrs, ...children) => ({{ tag, attrs, children }});
        const box = () => ({{ clear() {{}}, setAttribute() {{}}, replaceChildren() {{}} }});
        const shell = {{ meta: {{}}, addAll: {{}}, chip: box(), tiles: box(), failed: box(), noCover: box(), heads: box(), galleryBody: box() }};
        const sourceById = () => null, state = {{ mode: "grid" }};
        {media_function("renderGallery")}
        const head = (media, total) => {{
          renderGallery({{ source: "s", media, bytes: 0, total_media: total, total_bytes: 0, index: {{ created_at: 0 }}, files: [], folders: [] }});
          return shell.meta.textContent.replace(/ · (Index vom|index from) .*$/, "");
        }};
        const said = {{}};
        for (const lang of ["de", "en"]) {{
          setLang(lang);
          said[lang] = [head(1, 1), head(1, 3), head(0, 1), head(2, 2)];
        }}
        done(said);""")
    assert heads == {
        "de": ["1 Datei · 0 B", "1 Datei · 0 B · mit Unterordnern 3 Dateien · 0 B", "0 Dateien · 0 B · mit Unterordnern 1 Datei · 0 B",
               "2 Dateien · 0 B"],
        "en": ["1 file · 0 B", "1 file · 0 B · with subfolders 3 files · 0 B", "0 files · 0 B · with subfolders 1 file · 0 B", "2 files · 0 B"],
    }


def test_a_folder_of_a_drive_and_of_a_phone_says_one_unreadable_folder():
    seen = js(f"""{I18N}
        const node = (attrs, ...children) => ({{ attrs, children: children.flat().filter((c) => c != null && c !== false),
          addEventListener() {{}}, setAttribute() {{}} }});
        const el = (tag, attrs, ...children) => node({{ tag, ...attrs }}, ...children);
        const icon = () => null, reveal = () => {{}}, api = async () => null, renderFolder = () => {{}}, renderPhone = () => {{}};
        const ui = {{ tab: "contents" }}, renderToken = 1, drawTreemap = () => {{}}, renderContents = () => {{}}, renderLargest = () => {{}};
        let shown;
        const setView = (...parts) => (shown = parts.filter(Boolean));
        {PLACES}
        {function(APP_JS, "showFolder")}
        const text = (n) => (typeof n === "string" ? n : n.children.map(text).join(""));
        const find = (n, pick) => (typeof n === "string" ? [] : [...(pick(n) ? [n] : []), ...n.children.flatMap((c) => find(c, pick))]);
        const look = (count, place) => {{
          const data = {{ name: "x", path: "Phone/x", parent: "Phone", size: 0, files: count, dirs: count, errors: count, connected: true,
                         hidden: null, scan: {{ finished_at: 0 }}, entries: [] }};
          showFolder(data, 1, place);
          return [find(shown[0], (n) => n.attrs.class === "meta")[0].children[0], ...shown.slice(1).filter((n) => n.attrs.tag === "p").map(text)];
        }};
        const said = {{}};
        for (const lang of ["de", "en"]) {{
          setLang(lang);
          said[lang] = [look(1, DRIVE), look(1, phonePlace("mtp-1")), look(2, DRIVE)];
        }}
        done(said);""")
    assert seen == {
        "de": [["0 B · 1 Datei · 1 Ordner", "1 Ordner konnte nicht gelesen werden (fehlende Berechtigung). Seine Größe fehlt in der Summe."],
               ["0 B · 1 Datei · 1 Ordner", "1 Ordner konnte nicht gelesen werden (vom Handy gesperrt oder Lesefehler). Seine Größe fehlt in der Summe."],
               ["0 B · 2 Dateien · 2 Ordner", "2 Ordner konnten nicht gelesen werden (fehlende Berechtigung). Ihre Größe fehlt in der Summe."]],
        "en": [["0 B · 1 file · 1 folder", "1 folder could not be read (missing permission). Its size is not included."],
               ["0 B · 1 file · 1 folder", "1 folder could not be read (locked by the phone or a read error). Its size is not included."],
               ["0 B · 2 files · 2 folders", "2 folders could not be read (missing permission). Their size is not included."]],
    }
