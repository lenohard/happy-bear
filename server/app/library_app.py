"""PolarBear library API for the iOS library and web client.

Runs standalone (no PostgreSQL required) so a Mac mini can serve the library
and the web client:

    uvicorn app.library_app:app --host 127.0.0.1 --port 8082

Reads come from a read-only snapshot. The only write path is collection refresh
(`POST /v1/library/collections/{id}/refresh`), which appends newly published
tracks to the shared iCloud library.

There is no token check: the service is meant to stay on the tailnet
(`tailscale serve`, tailnet-only). Bind it to 127.0.0.1 and expose it
through Tailscale Serve — never on 0.0.0.0.
"""

from __future__ import annotations

import hashlib
import logging
import mimetypes
from pathlib import Path
from typing import Any, Iterator

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .collection_refresh import CollectionNotFound, CollectionRefreshError, refresh as refresh_collection
from .library import LibraryStore
from .media_mirror import MediaMirror, media_type

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent.parent / "web"
WEB_DIR.mkdir(parents=True, exist_ok=True)
store = LibraryStore()
mirror = MediaMirror(store)

NO_STORE = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}

router = APIRouter(prefix="/v1/library")


@router.get("/status")
def read_status() -> dict[str, Any]:
    return store.status().to_dict()


@router.post("/refresh")
def refresh_snapshot() -> dict[str, Any]:
    return store.refresh(force=True).to_dict()


@router.get("/folders")
def read_folders() -> list[dict[str, Any]]:
    return store.folders()


@router.get("/collections")
def read_collections(folder_id: str | None = None, includeArchived: bool = False) -> list[dict[str, Any]]:
    return store.collections(folder_id, includeArchived)


@router.post("/collections/{collection_id}/refresh")
def refresh_one_collection(collection_id: str) -> dict[str, Any]:
    try:
        result = refresh_collection(store, mirror.client, collection_id)
    except CollectionNotFound as exc:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": str(exc)})
    except CollectionRefreshError as exc:
        raise HTTPException(status_code=409, detail={"code": "COLLECTION_REFRESH_FAILED", "message": str(exc)})
    store.refresh(force=True)
    return result


@router.get("/collections/{collection_id}/tracks")
def read_collection_tracks(
    collection_id: str,
    page: int = 0,
    pageSize: int = 200,
    includeArchived: bool = False,
    archivedOnly: bool = False,
    order: str = "desc",
) -> dict[str, Any]:
    return store.tracks(collection_id, page, pageSize, includeArchived, archivedOnly, order)


@router.get("/tracks/continue")
def read_continue(limit: int = 20) -> list[dict[str, Any]]:
    return store.continue_listening(limit)


@router.get("/tracks/favorites")
def read_favorites(limit: int = 500) -> list[dict[str, Any]]:
    return store.favorites(limit)


@router.get("/search")
def read_search(q: str, limit: int = 50) -> list[dict[str, Any]]:
    return store.search(q, limit)


@router.get("/tracks/{track_id}")
def read_track(track_id: str) -> dict[str, Any]:
    detail = store.track_detail(track_id)
    if detail is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Track not found"})
    return detail


@router.get("/tracks/{track_id}/transcript")
def read_transcript(track_id: str, fullText: bool = False) -> dict[str, Any] | None:
    return store.transcript(track_id, fullText)


@router.get("/tracks/{track_id}/text")
def read_text(track_id: str) -> dict[str, Any]:
    return {"content": store.text_content(track_id)}


@router.get("/tracks/{track_id}/playback")
def read_playback(track_id: str) -> dict[str, str]:
    source = store.playback(track_id)
    if source is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "No playable source"})
    return source


def _range_response(path: Path, request: Request) -> StreamingResponse:
    size = path.stat().st_size
    range_header = request.headers.get("range")
    start, end, status = 0, size - 1, 200
    if range_header:
        try:
            unit, value = range_header.split("=", 1)
            if unit != "bytes" or "," in value:
                raise ValueError
            first, last = value.split("-", 1)
            if first:
                start = int(first)
                end = int(last) if last else size - 1
            else:
                length = int(last)
                start = max(0, size - length)
            if start < 0 or start >= size or end < start:
                raise ValueError
            end = min(end, size - 1)
            status = 206
        except ValueError:
            return StreamingResponse(iter(()), status_code=416, headers={"Content-Range": f"bytes */{size}"})
    length = end - start + 1

    def chunks() -> Iterator[bytes]:
        with path.open("rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining:
                block = handle.read(min(1024 * 1024, remaining))
                if not block:
                    break
                remaining -= len(block)
                yield block

    headers = {"Accept-Ranges": "bytes", "Content-Length": str(length), "Content-Disposition": "inline"}
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(chunks(), status_code=status, media_type=media_type(path), headers=headers)


@router.get("/mirror/status")
def read_mirror_status() -> dict[str, Any]:
    return mirror.status()


@router.post("/mirror/start")
def start_mirror() -> dict[str, Any]:
    try:
        return mirror.start_all()
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail={"code": "MEDIA_DISK_SPACE", "message": str(exc)})


@router.post("/mirror/tracks/{track_id}/start")
def start_track_mirror(track_id: str) -> dict[str, Any]:
    try:
        return mirror.start_one(track_id)
    except KeyError:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Track not found"})
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail={"code": "MEDIA_DISK_SPACE", "message": str(exc)})



@router.get("/mirror/tracks/{track_id}/status")
def read_track_mirror_status(track_id: str) -> dict[str, Any]:
    status = mirror.track_status(track_id)
    if status is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Track not found"})
    return status

@router.get("/mirror/files")
def read_mirror_files() -> list[dict[str, Any]]:
    return mirror.files()


@router.delete("/mirror/files/{track_id}")
def delete_mirror_file(track_id: str) -> dict[str, Any]:
    try:
        return mirror.delete(track_id)
    except KeyError:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "本地资源不存在"})
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail={"code": "MEDIA_DELETE_FAILED", "message": str(exc)})


@router.get("/tracks/{track_id}/audio")
def read_local_audio(track_id: str, request: Request) -> StreamingResponse:
    path = mirror.local_path(track_id)
    if path is None:
        error = mirror.track_error(track_id)
        message = error or "曲目尚未下载到本地硬盘"
        raise HTTPException(status_code=409, detail={"code": "MEDIA_NOT_DOWNLOADED", "message": message})
    return _range_response(path, request)


@router.get("/covers/{collection_id}")
def read_cover(collection_id: str) -> FileResponse:
    path = store.cover_path(collection_id)
    if path is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Cover not found"})
    return FileResponse(path)


@router.get("/cover")
def read_cover_by_path(path: str) -> FileResponse:
    resolved = store.cover_by_path(path)
    if resolved is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Cover not found"})
    return FileResponse(resolved)


app = FastAPI(title="PolarBear Library API", version="0.1.0")
app.include_router(router)


@app.exception_handler(HTTPException)
def handle_http_exception(_: Request, exc: HTTPException) -> JSONResponse:
    detail = exc.detail
    if isinstance(detail, dict) and "code" in detail:
        payload = detail
    else:
        payload = {"code": "REQUEST_FAILED", "message": str(detail)}
    return JSONResponse(status_code=exc.status_code, content={"error": payload})


@app.on_event("startup")
def on_startup() -> None:
    store.initialize()
    mirror.initialize()
    logger.info("library snapshot ready: %s", store.status().to_dict())


class WebClient(StaticFiles):
    """Serve the web client so a cached copy can never break it.

    index.html and app.js are one unit: a stale index.html paired with a fresh
    app.js (or the reverse) leaves the client half-initialised. Three layers
    prevent that:

    1. ``Cache-Control: no-store`` on every file, so nothing is reused.
    2. No ``ETag``/``Last-Modified``, so conditional requests can never answer
       "304 Not Modified" and keep an old body alive in the browser cache.
    3. index.html references the assets with a ``?v=<hash>`` query derived
       from their contents, so a changed asset always has a new URL and can
       never be served from a stale cache entry.
    """

    def asset_version(self) -> str:
        digest = hashlib.sha256()
        for name in ("app.js", "styles.css"):
            path = WEB_DIR / name
            digest.update(name.encode())
            digest.update(path.read_bytes() if path.exists() else b"")
        return digest.hexdigest()[:12]

    def file_response(self, full_path, stat_result, scope, status_code: int = 200) -> Response:
        path = Path(full_path)
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.name == "index.html":
            version = self.asset_version()
            html = path.read_text(encoding="utf-8")
            html = html.replace("./app.js", f"./app.js?v={version}")
            html = html.replace("./styles.css", f"./styles.css?v={version}")
            headers = dict(NO_STORE)
            # One-shot cleanup of any copy an older deploy left in the browser
            # cache. Chrome honours this; Safari ignores it harmlessly.
            headers["Clear-Site-Data"] = '"cache"'
            return Response(content=html, media_type="text/html", headers=headers)
        content = path.read_bytes()
        return Response(content=content, media_type=media_type, headers=NO_STORE)


app.mount("/", WebClient(directory=WEB_DIR, html=True), name="web")
