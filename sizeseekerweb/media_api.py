"""JSON API of the media gallery under /api/media (no UI yet).

Folder contents come from the media index only; no request parameter ever
reaches the file system or a device, except the folder path of
``POST /api/media/sources``, which is checked like every other path and only
remembered. Preview endpoints resolve ``source`` + ``path`` through the index
as well: a file that is not indexed is a 404, a path that is not plainly
relative a 400.
"""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel

from .media_index import (
    FolderNotFoundError,
    InvalidPathError,
    MediaIndexBusyError,
    MediaIndexManager,
    NotIndexedError,
    SourceDisconnectedError,
    UnknownSourceError,
)
from .media_preview import (
    FRAME_COUNT,
    DeviceBusyError,
    DeviceError,
    FfmpegMissingError,
    FramesJobBusyError,
    IndexOutdatedError,
    InsufficientSpaceError,
    NoPreviewError,
    NotCachedError,
    PreviewManager,
    PreviewsBusyError,
    WrongKindError,
)

SOURCE = Query(..., max_length=64)
FILE_PATH = Query(..., min_length=1, max_length=4096)


class SourceBody(BaseModel):
    source: str


class FolderBody(BaseModel):
    path: str


class FileBody(BaseModel):
    source: str
    path: str


def media_router(media: MediaIndexManager, error, checked_dir) -> APIRouter:
    """``error(status, code, message)`` and ``checked_dir(path)`` come from app.py."""
    router = APIRouter(prefix="/api/media")
    previews = media.previews or PreviewManager(media)

    def call(fn):
        """Runs a preview call and maps its errors to the API error format."""
        try:
            return fn()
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
            raise error(404, "not_cached", "Not in the preview cache and the source is not connected") from None
        except IndexOutdatedError:
            raise error(409, "index_outdated", "The file changed since indexing - re-index the source") from None
        except DeviceBusyError:
            raise error(503, "device_busy", "The phone is busy with a transfer") from None
        except DeviceError:
            raise error(503, "device_error", "The phone could not be read (locked or unplugged?)") from None
        except PreviewsBusyError:
            raise error(409, "previews_running", "Previews are being generated") from None
        except FramesJobBusyError:
            raise error(409, "frames_job_running", "A transfer is already running") from None
        except InsufficientSpaceError:
            raise error(507, "insufficient_space", "Not enough free space in the data folder") from None

    def jpeg(request: Request, key: str, data: bytes) -> Response:
        # The URL names the file, not its content: browsers revalidate (cheap 304 via the content key).
        headers = {"ETag": f'"{key}"', "Cache-Control": "private, no-cache"}
        if request.headers.get("if-none-match") == headers["ETag"]:
            return Response(status_code=304, headers=headers)
        return Response(content=data, media_type="image/jpeg", headers=headers)

    @router.get("/sources")
    def sources():
        return media.sources()

    @router.post("/sources", status_code=201)
    def add_source(body: FolderBody):
        path = checked_dir(body.path)
        try:
            return media.add_folder(path)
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
        sort: str = Query("auto", pattern="^(auto|name|date|size)$"),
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

    @router.get("/view")
    def view(request: Request, source: str = SOURCE, path: str = FILE_PATH):
        return jpeg(request, *call(lambda: previews.view(source, path)))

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

    @router.get("/previews")
    def previews_status():
        return previews.status()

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

    return router
