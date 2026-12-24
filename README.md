# SizeSeekerWeb

**See what takes up space on your drives – right in your browser.**

SizeSeekerWeb is a small local disk usage analyzer for Windows. It scans a drive or folder once in the
background, then lets you click through your folders instantly: sizes, percentage bars, a treemap and a list of
the largest files. It runs only on your own PC (`127.0.0.1`) – nothing is uploaded anywhere.

It is the web successor of [SizeSeeker](https://github.com/DenisMaslov02/sizeseeker), a Java/Swing desktop app.

![Folder view with treemap and size bars](docs/screenshot-contents.jpg)

![Largest files in dark mode](docs/screenshot-largest.jpg)

## Features

- **Search everything**: index all local disks once, then find any file or folder by name in milliseconds –
  several words (`holiday mp4`) or wildcards (`*.pdf`, `report_202?.docx`), then show it in Explorer or open
  the folder in SizeSeekerWeb
- **Duplicates** found automatically after indexing: copied folders (matched by their contents, so
  "Project - Kopie" is found too) and files with the same name and size, 1 MB and up, sorted by wasted space.
  "Check contents" compares checksums per group and recognises hard links. The duplicate search only shows what it
  finds, it never deletes anything.
- **Media gallery**: collect pictures and videos from drives, SD cards and phones, give them target folders, then copy
  or move them with every copy checked – see [below](#media-gallery)
- **Drive overview** with free/used space for every drive, **"Scan all"** to pre-scan all local disks one
  after another (folders then open instantly), and an option to do that automatically whenever the app starts –
  handy for slow HDDs. Phones connected by USB are listed there too; a phone with a finished scan keeps its tile
  when it is unplugged, greyed with "Not connected · As of" and the time of the scan, and its result can still be
  browsed until the app ends (results of up to four phones are kept in memory).
- **Background scan** with live progress (folders, files, size, elapsed time) and cancel
- **Instant browsing** after the scan: sizes and share of every folder and file
- **Treemap** of the current folder – click a tile to open that folder
- **Sort & filter** by size, name or type
- **Largest files** in a folder and all subfolders (1 MB and up)
- **Show in Explorer** – opens the folder or selects the file and brings the Explorer window to the front (files are never opened or executed)
- **German / English** UI, light and dark mode
- **Tray icon** with "Open" and "Quit"

Colors of the percentage bars follow the original SizeSeeker: up to 10 % green, above 10 % blue, from 80 % red.

## Media gallery

The "Media" area brings pictures and videos from A to B in three steps. Nothing is copied before you start it in step 3.

1. **Collect** – open a source: a drive, an SD card, a phone connected by USB (MTP) or any folder of the PC you add.
   Index it once, then browse tiles with previews and put files into the basket, also from several folders and sources.
   In the details of a video, **Play** shows it in the page and **Open in Windows player** in the default program for
   its type, which also helps with formats the browser cannot play. A video on a phone is transferred to the PC first,
   with progress and cancel; the two watched last stay there until the next start of the app. Nothing changes on the phone.
   The details also show six stills of the video. For drives and folders of the PC they are made in the background once
   all tiles are there. That can take hours; it pauses while files are copied or a video is played, and can be cancelled
   and continued. For a video on a phone they are made when you ask for them.
2. **Distribute** – give the files in the basket a target folder by clicking or dragging. You can look into target
   folders, create new ones and rename them; files that are planned for a renamed folder follow. Targets are always
   folders on drives of the PC, never on a phone.
3. **Review & run** – shows the plan for every target folder and the free space before and after. The run cannot start
   if a drive does not have enough space. Choose what happens to the originals:

- **Copy** (the default): the originals stay where they are. Every copy is read back from the disk after writing and
  compared with the original by checksum (SHA-256). It keeps the modification date. Existing files are never overwritten:
  if the folder has a file with the same name and the same content, the file counts as saved already; with another
  content, the copy becomes `Name (1).jpg`. Repeating a run therefore only copies what is missing.
- **Move**: first the same as copying, and nothing is deleted meanwhile. Originals on a phone are read a second time and
  compared again. Only when that run got to its end, the app asks whether to delete the originals that have a checked
  copy, and you have to type `LÖSCHEN` to confirm. Right before each original is deleted, the app makes sure that it and
  its copy have not changed. Whenever there is any doubt, the original stays, and the result says why.

| Originals on | are deleted |
|---|---|
| a phone | **for good** – phones have no recycle bin |
| a drive of the PC | into the Windows recycle bin; if the drive has none or it is too full, the original stays |

A run goes on when you close the page, and the page shows it again when you come back. "Cancel" ends it after the current
file, "Cancel at once" in the middle of it; the unfinished copy is removed. Originals can only be deleted right after
their own run: not after another run, and not after the app was restarted.

Every run writes a **log** with the source, target, checksums and result of every file and of every deletion. It is linked
in the result and kept as `%LOCALAPPDATA%\SizeSeekerWeb\media\runs\<run id>.jsonl` (one JSON object per line); the app
itself never deletes it (uninstalling does). Without a log nothing is copied or deleted.

## Install (Windows)

1. Download `SizeSeekerWeb-Setup-<version>.exe` from the [releases](https://github.com/DenisMaslov02/SizeSeekerWeb/releases).
2. Run it. No admin rights are needed – it installs into your user profile.
3. Start **SizeSeekerWeb** from the Start menu. Your browser opens at <http://127.0.0.1:38765/>,
   and a tray icon appears next to the clock. Use it to reopen the page or to quit.

Windows SmartScreen may warn about an unknown publisher because the installer is not code-signed.
Choose *More info → Run anyway* if you trust the release.

## Run from source

Requires Python 3.12+.

```bash
git clone https://github.com/DenisMaslov02/SizeSeekerWeb.git
cd SizeSeekerWeb
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
python -m sizeseekerweb            # tray icon + browser
python -m sizeseekerweb --no-tray  # console mode, stop with Ctrl+C
```

Options: `--port <n>` (or env `SIZESEEKERWEB_PORT`), `--no-browser`, `--no-tray`.
Env `SIZESEEKERWEB_DATA` moves the data folder (logs, search index), e.g. for a second dev instance.
Logs are written to `%LOCALAPPDATA%\SizeSeekerWeb\sizeseekerweb.log`.

## Build the installer

```powershell
winget install JRSoftware.InnoSetup
powershell -ExecutionPolicy Bypass -File packaging\build.ps1
```

This creates `dist\SizeSeekerWeb\` (PyInstaller, no console window) and `dist\SizeSeekerWeb-Setup-<version>.exe`
(Inno Setup). Pushing a tag like `v1.0.0` builds the installer in GitHub Actions and attaches it to a release.

### ffmpeg (video previews)

The media gallery uses **ffmpeg/ffprobe** for video tiles, durations and stills. The installer bundles a pinned
**LGPL** "shared" build (no `--enable-gpl`, no `--enable-nonfree`) for win64 from
[FFmpeg-Builds](https://github.com/FFmpeg-Builds/FFmpeg-Builds) (formerly BtbN/FFmpeg-Builds):
release `autobuild-2026-11-30-12-45`, archive `ffmpeg-n9.1-7-gb19b76de55-win64-lgpl-shared-9.1.zip` (FFmpeg 9.1
branch, commit `b19b76de55`). Shared means two small programs, `ffmpeg.exe` and `ffprobe.exe`, and the FFmpeg
libraries they both load: `avcodec-63.dll`, `avdevice-63.dll`, `avfilter-12.dll`, `avformat-63.dll`, `avutil-61.dll`,
`swresample-7.dll` and `swscale-10.dll`, all in `_internal\ffmpeg\` of the app. FFmpeg is licensed under the LGPL v3
(`--enable-version3`); its license text ships as `_internal\ffmpeg\LICENSE.txt` next to the programs, and the source
code is available from <https://ffmpeg.org/> and the FFmpeg-Builds release above. ffmpeg runs as a separate program;
SizeSeekerWeb only calls it.

`packaging\build.ps1` downloads that archive, checks its SHA256 (the build stops on a mismatch), and extracts the two
programs, the seven DLLs and `LICENSE.txt` into an emptied `packaging\ffmpeg\` (not in git; skipped when the pinned
version is already there completely). Nothing else of the archive is bundled (no `ffplay.exe`, no `lib`, `include` or
`doc`). Version, file name, checksum and the list of files are constants at the top of the script; the list is also
`FFMPEG_FILES` in `packaging\sizeseekerweb.spec`.

**Developers:** run `powershell -ExecutionPolicy Bypass -File packaging\build.ps1 -FfmpegOnly` once; the app finds
`packaging\ffmpeg\` when run from source. Otherwise ffmpeg/ffprobe on `PATH` are used. Without any ffmpeg the app works
as before, only videos get no previews (`GET /api/media/previews` shows `"ffmpeg": false`). Tests that need ffmpeg are
skipped when none is found.

## How it works

| Part | Tech |
|---|---|
| Backend | Python, FastAPI, Uvicorn |
| Scanner | `os.scandir` with a pool of worker threads; keeps a tree of directories with aggregated sizes |
| Frontend | Plain HTML/CSS/JavaScript modules, no build step, works offline |
| Tray | pystray + Pillow |
| Packaging | PyInstaller + Inno Setup |

- The scan keeps **directories only** (plus every file of 1 MB or more for the "largest files" view). Files of the
  folder you are looking at are listed live. A fully scanned system drive with ~1.5 million files takes about
  20–30 seconds and ~150 MB of RAM; up to four scans are kept in memory.
- **Search index** ("Index everything" on the start page): walks every fixed local disk with NTFS, ReFS or exFAT
  (cloud drives such as Google Drive and network/USB drives are skipped) and streams all names into flat files
  under `%LOCALAPPDATA%\SizeSeekerWeb\index`. Searching memory-maps those files and uses `bytes.find` on the
  lowercased names. Measured on a PC with five disks: 5.07 million entries, built in 5.5 minutes, 381 MB on disk,
  searches in 3–150 ms. The index is only rebuilt when you click "Re-index"; the old one stays searchable until
  the new one is complete. Uninstalling removes it. An unfinished index, left when the app ended during indexing,
  is removed at the next start.
- Symlinks and junctions are not followed, so nothing is counted twice.
- Sizes are logical file sizes. Folders without read permission are skipped and reported.

### Security

The server listens on `127.0.0.1` only. Requests must carry a `Host` header for that address (protects against
DNS rebinding), and every state-changing request needs a custom header that other websites cannot send – so a
web page you visit cannot start scans or open Explorer windows. A strict Content Security Policy is set, and
`Cross-Origin-Resource-Policy: same-origin` keeps other web pages from embedding the app's pictures, videos and
scripts.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/drives` | drives with total/used/free bytes |
| POST | `/api/scans` `{"path"}` | start a scan |
| GET | `/api/scans/current` | progress of the current scan |
| DELETE | `/api/scans/current` | cancel |
| GET / POST / DELETE | `/api/scans/all` | status / start / cancel "scan all local drives" |
| GET / PUT | `/api/settings` | settings, e.g. `{"scan_on_start": true}` |
| GET | `/api/folder?path=` | entries of a folder with sizes and percentages |
| GET | `/api/largest?path=&limit=` | largest files below a folder |
| POST | `/api/reveal` `{"path"}` | show in Explorer |
| GET | `/api/index` | search index info and build progress |
| POST | `/api/index` | build the search index of all local disks |
| DELETE | `/api/index/build` | cancel indexing |
| GET | `/api/search?q=&kind=all\|dir\|file&limit=` | search names (words and `*`/`?` wildcards) |
| GET | `/api/duplicates?kind=&q=&offset=&limit=` | duplicate groups of the current index |
| POST | `/api/duplicates/{id}/verify` | compare the contents of one group |
| GET / DELETE | `/api/duplicates/verify` | progress / cancel of the running check |

Media gallery, plan, target folders and runs:

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/media/full?source=&path=` | a picture for zooming in: the original, or a JPEG of it (HEIC, DNG, pictures on a phone) |
| GET | `/api/media/play?source=&path=` | can the video be played now, or does it have to be transferred from the phone first |
| POST | `/api/media/play` `{"source", "path"}` | transfer a video from a phone for playing |
| GET / DELETE | `/api/media/frames/job` | progress / cancel of the transfer |
| GET | `/api/media/video?source=&path=` | the video itself, also in parts (`Range`) |
| POST | `/api/media/open` `{"source", "path"}` | open the video in the default program of Windows; only videos |
| GET / PUT | `/api/media/plan` | the basket with the target folder of every file |
| GET | `/api/media/browse?path=` | subfolders, pictures and videos of a target folder |
| POST | `/api/media/browse/folder` `{"parent", "name"}` | create a target folder |
| PATCH | `/api/media/browse/folder` `{"path", "name"}` | rename a target folder; the plan follows |
| GET | `/api/media/runs/check` | what a run would do now: files, skipped files, space needed and free |
| POST | `/api/media/runs` `{"mode": "copy"\|"move"}` | copy and check what the stored plan says; deletes nothing |
| GET / DELETE | `/api/media/runs/current` | progress / cancel after the current file (`?now=true`: at once) |
| GET | `/api/media/runs/current/files?since=&limit=` | files of the run that changed after the revision `since` |
| GET | `/api/media/runs/{id}/log` | log of a run |
| GET | `/api/media/runs/{id}/delete` | which originals of a finished move can be deleted, and how |
| POST | `/api/media/runs/{id}/delete` `{"confirm": "LÖSCHEN", "files": [1, 2]}` | delete these originals |

All requests other than GET need the header `X-SizeSeeker: 1`.

## Tests

```bash
python -m pytest
```

## License

[MIT](LICENSE)

### pi-heif (HEIC/HEIF pictures)

Pillow cannot read HEIC/HEIF pictures by itself. SizeSeekerWeb uses **pi-heif 1.4.0** (BSD-3-Clause), a decoder
only: it cannot write HEIC/HEIF and has no encoder (unlike pillow-heif, whose wheels contain the GPL encoder x265).
Its Windows wheel brings libheif 1.23.0 and the HEVC decoder libde265 1.1.1 (both LGPL v3) and the MinGW runtime
(GCC 16.1.0 runtime, GPL v3 with the GCC Runtime Library Exception; winpthreads, MIT and BSD-3-Clause), all as
separate DLLs that the installer puts unchanged into `_internal`. Their license texts, the source code links and which
DLL is which are in `_internal\licenses\pi-heif\` (`README.txt` there), taken from `packaging\licenses\pi-heif\` and
from the wheel. `pyproject.toml` pins the version; the build stops if pi-heif or one of its DLLs is missing. Without
pi-heif (from source) the app works as before, only HEIC/HEIF pictures get no previews.
