"""JSON API of the media gallery under /api/media.

Folder contents come from the media index only; no request parameter ever
reaches the file system or a device, except folder paths that are checked like
every other path: the one of ``POST /api/media/sources`` and the target folders
of ``PUT /api/media/plan`` are only remembered, the one of
``GET /api/media/browse`` (and ``/browse/summary``) is only listed. Preview endpoints resolve ``source`` +
``path`` through the index as well: a file that is not indexed is a 404, a path
that is not plainly relative a 400. ``GET /api/media/full`` serves the original of a local
picture itself if browsers know its format; everything else, and all pictures from a phone,
as a JPEG made from it. The same goes for playing videos:
``GET /api/media/video`` serves the original of a local video, and of one on a phone
the copy that ``POST /api/media/play`` transferred into the data folder.
``POST /api/media/open`` starts the user's default program with that file, see
:func:`system.open_video`. Both only for the extensions of videos.
``POST /api/media/reveal`` shows an indexed file of a connected phone in Explorer, its
folder opened and the file selected, see :mod:`shell_reveal`; whether that is possible
here, says ``reveal`` of each source in ``GET /api/media/sources``.
Files in target folders are not indexed;
their tiles are served for tokens issued by ``browse``, never for a path.
``POST /api/media/runs`` copies what the stored plan says, and ``POST /api/media/runs/{id}/delete``
deletes originals of exactly that run, named by their numbers, see :mod:`media_transfer`.
``POST`` and ``PATCH /api/media/browse/folder`` create and rename a single target folder, also there.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import shell_reveal
from .media_index import (
    FolderNotFoundError,
    InvalidPathError,
    MediaIndexBusyError,
    MediaIndexManager,
    NotIndexedError,
    SourceDisconnectedError,
    UnknownSourceError,
)
from .media_plan import MAX_BODY, PlanError, PlanStore, TargetBrowser
from .media_preview import (
    FILE_MISSING,
    FRAME_COUNT,
    Activity,
    CacheLockedError,
    DeviceBusyError,
    DeviceError,
    FfmpegMissingError,
    FramesJobBusyError,
    IndexOutdatedError,
    InsufficientSpaceError,
    NoPreviewError,
    NotCachedError,
    NotTransferredError,
    OpenError,
    PreviewManager,
    PreviewsBusyError,
    WrongKindError,
)
from .media_transfer import TransferError, TransferManager
from .system import PathError

log = logging.getLogger(__name__)

SOURCE = Query(..., max_length=64)
FILE_PATH = Query(..., min_length=1, max_length=4096)
VIDEO_TYPES = {  # MEDIA_VIDEO_EXTENSIONS; what the Windows registry says about them may be anything
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".3gp": "video/3gpp",
    ".mkv": "video/x-matroska", ".avi": "video/x-msvideo", ".webm": "video/webm",
}
OPEN_ERRORS = {  # reasons of an OpenError
    "not_found": (404, "File not found"),
    "unsupported": (501, "Opening videos is only available on Windows"),
    "open_failed": (500, "Windows could not open the video"),
}


class SourceBody(BaseModel):
    source: str


class FolderBody(BaseModel):
    path: str


class FileBody(BaseModel):
    source: str
    path: str


class RunBody(BaseModel):
    mode: Literal["copy", "move"]


class NewFolderBody(BaseModel):
    parent: str
    name: str


class RenameBody(BaseModel):
    path: str
    name: str


class VideoResponse(FileResponse):
    """Counts as being played until it is sent or the connection is gone, whatever becomes of it."""

    def __init__(self, path: str, playing: Activity, **kwargs) -> None:
        super().__init__(path, **kwargs)
        self.playing = playing

    async def __call__(self, scope, receive, send) -> None:
        with self.playing:
            await super().__call__(scope, receive, send)


def media_router(media: MediaIndexManager, error, checked_dir) -> APIRouter:
    """``error(status, code, message)`` and ``checked_dir(path)`` come from app.py."""
    router = APIRouter(prefix="/api/media")
    previews = media.previews or PreviewManager(media)
    plan = PlanStore(media)
    browser = TargetBrowser(previews)
    transfers = TransferManager(media, plan)

    def call(fn):
        """Runs a preview call and maps its errors to the API error format."""
        try:
            return fn()
        except PlanError as exc:
            raise error(exc.status, exc.code, exc.message) from None
        except PathError as exc:
            raise error(400, exc.code, str(exc)) from None
        except InvalidPathError:
            raise error(400, "invalid_path", "Path must be relative to the source") from None
        except UnknownSourceError:
            raise error(404, "not_found", "Unknown source") from None
        except NotIndexedError:
            raise error(409, "not_indexed", "This source has not been indexed yet") from None
        except FolderNotFoundError:
            raise error(404, "not_found", "File not in the media index") from None
        except SourceDisconnectedError:
            raise error(409, "source_disconnected", "The source is not connected") from None
        except WrongKindError as exc:
            raise error(400, "wrong_kind", f"Not possible for this file ({exc.reason})") from None
        except FfmpegMissingError:
            raise error(503, "ffmpeg_missing", "ffmpeg was not found: no video previews") from None
        except NoPreviewError as exc:
            raise error(404, "no_preview", f"No preview for this file ({exc.reason})") from None
        except NotCachedError:
            raise error(404, "not_cached", "Not in the preview cache") from None
        except IndexOutdatedError as exc:
            if exc.code == FILE_MISSING:
                raise error(409, FILE_MISSING, "The file is no longer there - re-index the source") from None
            raise error(409, "index_outdated", "The file changed since indexing - re-index the source") from None
        except DeviceBusyError:
            raise error(503, "device_busy", "The phone is busy with a transfer") from None
        except DeviceError:
            raise error(503, "device_error", "The phone could not be read (locked or unplugged?)") from None
        except CacheLockedError:
            raise error(503, "cache_locked", "The preview could not be saved, another program has it open") from None
        except PreviewsBusyError:
            raise error(409, "previews_running", "Previews are being generated") from None
        except FramesJobBusyError:
            raise error(409, "frames_job_running", "A transfer is already running") from None
        except NotTransferredError:
            raise error(409, "not_transferred", "The video has to be transferred from the phone first") from None
        except OpenError as exc:
            status, message = OPEN_ERRORS[exc.reason]
            raise error(status, exc.reason, message) from None
        except InsufficientSpaceError:
            raise error(507, "insufficient_space", "Not enough free space in the data folder") from None

    def jpeg(request: Request, key: str, data: bytes) -> Response:
        return picture(request, key, "image/jpeg", data)

    def picture(request: Request, key: str, media_type: str, content: bytes | str) -> Response:
        """``content``: the data, or the path of a file."""
        # The URL names the file, not its content: browsers revalidate (cheap 304 via the content key).
        headers = {"ETag": f'"{key}"', "Cache-Control": "private, no-cache"}
        if request.headers.get("if-none-match") == headers["ETag"]:
            return Response(status_code=304, headers=headers)
        if isinstance(content, str):
            return FileResponse(content, media_type=media_type, headers=headers)
        return Response(content=content, media_type=media_type, headers=headers)

    def can_reveal(items: list[dict]) -> list[dict]:
        """``reveal``: can "Open folder in Explorer" show the files of the source?"""
        phones = shell_reveal.available()
        for item in items:
            item["reveal"] = phones if item.get("type") == "mtp" else sys.platform == "win32"
        return items

    @router.get("/sources")
    def sources():
        return can_reveal(media.sources())

    @router.post("/sources", status_code=201)
    def add_source(body: FolderBody):
        path = checked_dir(body.path)
        try:
            return can_reveal([media.add_folder(path)])[0]
        except OSError:
            raise error(400, "unsupported_folder", "The drive of this folder cannot be identified") from None

    @router.delete("/sources/{source_id}")
    def remove_source(source_id: str):
        try:
            media.remove_folder(source_id)
        except UnknownSourceError:
            raise error(404, "not_found", "Unknown source") from None
        except ValueError:
            raise error(400, "not_removable", "Only added folders can be removed") from None
        except MediaIndexBusyError:
            raise error(409, "media_index_running", "This source is being indexed") from None
        return {"removed": True}

    @router.get("/index")
    def index_status():
        return media.status()

    @router.post("/index", status_code=202)
    def start_index(body: SourceBody):
        try:
            media.start(body.source)
        except MediaIndexBusyError:
            raise error(409, "media_index_running", "Media indexing is already running") from None
        except SourceDisconnectedError:
            raise error(409, "source_disconnected", "The source is not connected") from None
        except UnknownSourceError:
            raise error(404, "not_found", "Unknown source") from None
        return media.status()

    @router.delete("/index")
    def cancel_index():
        return {"cancelled": media.cancel()}

    @router.get("/folder")
    def folder(
        source: str = Query(..., max_length=64),
        path: str = Query("", max_length=4096),
        sort: str = Query("auto", pattern="^(auto|name|oldest|newest|size)$"),
    ):
        try:
            data = media.folder(source, path, sort)
        except InvalidPathError:
            raise error(400, "invalid_path", "Path must be relative to the source") from None
        except UnknownSourceError:
            raise error(404, "not_found", "Unknown source") from None
        except NotIndexedError:
            raise error(409, "not_indexed", "This source has not been indexed yet") from None
        except FolderNotFoundError:
            raise error(404, "not_found", "Folder not in the media index") from None
        previews.annotate(source, data["files"], data["path"])
        return data

    # ------------------------------------------------------------ previews
    @router.get("/thumb")
    def thumb(request: Request, source: str = SOURCE, path: str = FILE_PATH):
        return jpeg(request, *call(lambda: previews.thumb(source, path)))

    @router.get("/cover")
    def cover(request: Request, source: str = SOURCE, path: str = FILE_PATH):
        """A picture for a folder: any tile of it the cache has already. Never makes one."""
        return jpeg(request, *call(lambda: previews.folder_cover(source, path)))

    @router.get("/view")
    def view(request: Request, source: str = SOURCE, path: str = FILE_PATH):
        return jpeg(request, *call(lambda: previews.view(source, path)))

    @router.get("/full")
    def full(request: Request, source: str = SOURCE, path: str = FILE_PATH):
        """A picture for zooming in: the original, or what was made from it in (nearly) full size."""
        return picture(request, *call(lambda: previews.full(source, path)))

    @router.get("/frames")
    def frames(source: str = SOURCE, path: str = FILE_PATH):
        info = call(lambda: previews.frames(source, path))
        info["frames"] = [
            "/api/media/frame?" + urlencode({"source": source, "path": info["path"], "i": i})
            for i in range(FRAME_COUNT)
        ] if info["available"] else []
        return info

    @router.get("/frame")
    def frame(request: Request, source: str = SOURCE, path: str = FILE_PATH,
              i: int = Query(..., ge=0, lt=FRAME_COUNT)):
        return jpeg(request, *call(lambda: previews.frame(source, path, i)))

    @router.post("/frames", status_code=202)
    def start_frames(body: FileBody):
        return call(lambda: previews.start_frames_job(body.source, body.path)).status()

    @router.get("/frames/job")
    def frames_job():
        job = previews.job
        return {"job": job.status() if job else None}

    @router.delete("/frames/job")
    def cancel_frames_job():
        return {"cancelled": previews.cancel_frames_job()}

    # ------------------------------------------------------------ playing videos
    @router.get("/play")
    def play_info(source: str = SOURCE, path: str = FILE_PATH):
        """Can the video be played right now, or does it have to come from the phone first? Changes nothing."""
        return call(lambda: previews.play_info(source, path))

    @router.post("/play", status_code=202)
    def start_play(body: FileBody):
        """Transfers a video from a phone; ``/frames/job`` shows the progress and cancels."""
        job = call(lambda: previews.start_play_job(body.source, body.path))
        return {"ready": job is None, "job": job.status() if job else None}

    @router.get("/video")
    def video(source: str = SOURCE, path: str = FILE_PATH):
        """The video itself; answers range requests, so that the browser can jump."""
        file = call(lambda: previews.video_file(source, path))
        return VideoResponse(file, previews.playing, media_type=VIDEO_TYPES[os.path.splitext(file)[1].lower()],
                             headers={"Cache-Control": "private, no-cache"})

    @router.post("/open")
    def open_video(body: FileBody):
        call(lambda: previews.open_video(body.source, body.path))
        return {"ok": True}

    # ------------------------------------------------------------ Explorer
    @router.post("/reveal")
    def reveal(body: FileBody):
        """A file of a phone in Explorer: its folder opened, the file selected. Opens nothing else.

        Only for files in the index; the device comes from the connected source, the path from
        the index. Local files go through ``POST /api/reveal``.
        """
        entry = call(lambda: media.file_entry(body.source, body.path))
        source = next((s for s in media.provider.sources() if s.id == body.source), None)
        if source is None or not source.connected:
            raise error(409, "source_disconnected", "The source is not connected")
        try:
            result = shell_reveal.reveal_phone_file(source, entry["path"])
        except shell_reveal.RevealError as exc:
            status, message = shell_reveal.REASONS[exc.reason]
            raise error(status, exc.reason, message) from None
        return {"ok": True, "selected": result["selected"]}

    @router.get("/previews")
    def previews_status(source: str | None = Query(None, max_length=64)):
        return previews.status(source)

    @router.post("/previews", status_code=202)
    def start_previews(body: SourceBody):
        call(lambda: previews.start(body.source))
        return previews.status()

    @router.delete("/previews")
    def cancel_previews():
        return {"cancelled": previews.cancel()}

    @router.delete("/cache")
    def clear_cache():
        call(previews.clear_cache)
        return {"cleared": True, "cache": previews.cache.size()}

    # ------------------------------------------------------------ plan and target folders
    @router.get("/plan")
    def get_plan():
        return plan.describe()

    @router.put("/plan")
    async def put_plan(request: Request):
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                raise error(413, "plan_too_large", "The plan is too large")
        try:
            saved = await run_in_threadpool(call, lambda: plan.replace(bytes(body)))
        except OSError:
            log.exception("could not write the plan")
            raise error(500, "plan_not_saved", "The plan could not be written to the data folder") from None
        return {"saved": saved}

    @router.get("/browse")
    def browse(path: str = Query(..., max_length=4096), files: bool = True):
        return call(lambda: browser.browse(path, checked_dir, files))

    @router.get("/browse/summary")
    def browse_summary(path: str = Query(..., max_length=4096)):
        return call(lambda: browser.summary(path, checked_dir))

    @router.get("/browse/thumb")
    def browse_thumb(request: Request, token: str = Query(..., max_length=64)):
        return jpeg(request, *call(lambda: browser.thumb(token)))

    def transfer(fn):
        try:
            return fn()
        except TransferError as exc:
            refused = error(exc.status, exc.code, exc.message)
            refused.detail.update(exc.info)  # e.g. the drives without enough space
            raise refused from None

    @router.post("/browse/folder", status_code=201)
    def create_folder(body: NewFolderBody):
        return transfer(lambda: transfers.create_folder(body.parent, body.name))

    @router.patch("/browse/folder")
    def rename_folder(body: RenameBody):
        """The plan follows: ``moved`` is the number of files whose target changed with it."""
        return transfer(lambda: transfers.rename_folder(body.path, body.name))

    # ------------------------------------------------------------ copying and checking
    @router.get("/runs/check")
    def check_run():
        """What starting a run would do right now. Changes nothing."""
        return transfers.check()

    @router.post("/runs", status_code=202)
    def start_run(body: RunBody):
        transfer(lambda: transfers.start(body.mode))
        return transfers.status()

    @router.get("/runs/current")
    def current_run():
        return transfers.status()

    @router.get("/runs/current/files")
    def current_run_files(since: int = Query(0, ge=0), limit: int = Query(1000, ge=1, le=10_000)):
        """The files that changed after the revision ``since``; ``more``: ask again with the returned one."""
        return transfers.changes(since, limit)

    @router.delete("/runs/current")
    def cancel_run(now: bool = False):
        return {"cancelled": transfers.cancel(now)}

    @router.get("/runs/{run_id}/log")
    def run_log(run_id: str):
        text = transfers.log_text(run_id)
        if text is None:
            raise error(404, "not_found", "Unknown run")
        return Response(text, media_type="text/plain; charset=utf-8")

    # ------------------------------------------------------------ deleting the originals after moving
    @router.get("/runs/{run_id}/delete")
    def preview_delete(run_id: str):
        """What can be deleted and where it would go. Changes nothing."""
        return transfer(lambda: transfers.delete_preview(run_id))

    @router.post("/runs/{run_id}/delete", status_code=202)
    async def delete_originals(run_id: str, request: Request):
        body = bytearray()  # checked byte by byte, without the conversions of a model
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                raise error(413, "invalid_request", "The request is too large")
        await run_in_threadpool(transfer, lambda: transfers.delete(run_id, bytes(body)))
        return transfers.status()

    return router
