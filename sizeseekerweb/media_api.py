"""JSON API of the media gallery under /api/media (no UI yet).

Folder contents come from the media index only; no request parameter ever
reaches the file system or a device, except the folder path of
``POST /api/media/sources``, which is checked like every other path and only
remembered.
"""

from __future__ import annotations

from fastapi import APIRouter, Query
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


class SourceBody(BaseModel):
    source: str


class FolderBody(BaseModel):
    path: str


def media_router(media: MediaIndexManager, error, checked_dir) -> APIRouter:
    """``error(status, code, message)`` and ``checked_dir(path)`` come from app.py."""
    router = APIRouter(prefix="/api/media")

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
            return media.folder(source, path, sort)
        except InvalidPathError:
            raise error(400, "invalid_path", "Path must be relative to the source") from None
        except UnknownSourceError:
            raise error(404, "not_found", "Unknown source") from None
        except NotIndexedError:
            raise error(409, "not_indexed", "This source has not been indexed yet") from None
        except FolderNotFoundError:
            raise error(404, "not_found", "Folder not in the media index") from None

    return router
