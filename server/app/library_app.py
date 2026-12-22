"""PolarBear library API for the iOS library and web client.

Runs standalone (no PostgreSQL required) so a Mac mini can serve the library
and the web client:

    uvicorn app.library_app:app --host 127.0.0.1 --port 8082

Reads come from a read-only snapshot. The write paths are collection refresh
(`POST /v1/library/collections/{id}/refresh`), which appends newly published
tracks to the shared iCloud library, and playback progress
(`POST /v1/library/tracks/{id}/playback`), which stores the web client's
position in the same `playback_states` rows the iOS app uses.

There is no token check: the service is meant to stay on the tailnet
(`tailscale serve`, tailnet-only). Bind it to 127.0.0.1 and expose it
through Tailscale Serve — never on 0.0.0.0.
"""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Iterator
from urllib.parse import quote, urlsplit
from urllib.request import Request as UrlRequest, urlopen
import zipfile

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.responses import RedirectResponse
from starlette.routing import Mount, Route

from .collection_refresh import CollectionNotFound, CollectionRefreshError, refresh as refresh_collection
from .library import LibraryStore
from .library_playback import PlaybackTrackNotFound, PlaybackWriteError, save_playback
from .library_ai import initialize as initialize_ai
from .library_ai import router as ai_router
from .media_mirror import USER_AGENT, MediaMirror, media_type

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
    except Exception as exc:  # noqa: BLE001 - never surface a bare 500 to the client
        logger.exception("collection refresh crashed: %s", collection_id)
        raise HTTPException(status_code=503, detail={"code": "COLLECTION_REFRESH_UNAVAILABLE", "message": f"刷新失败：{exc}"})
    status = store.refresh(force=True)
    if status.error:
        # New tracks are already in the shared database; only the read snapshot
        # is stale, so say so instead of pretending the page is up to date.
        result = {**result, "snapshotError": status.error}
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
    if mirror.local_path(track_id) is not None:
        source["localUrl"] = f"/v1/library/tracks/{quote(track_id, safe='')}/audio"
    return source


class PlaybackUpdate(BaseModel):
    position: float
    duration: float | None = None
    # Epoch milliseconds of when the client recorded this position; used for the
    # last-write-wins comparison against what the phone already wrote.
    at: int | None = None


@router.post("/tracks/{track_id}/playback")
def write_playback(track_id: str, payload: PlaybackUpdate) -> dict[str, Any]:
    """Store web playback progress in the shared library so iOS picks it up."""
    try:
        result = save_playback(store, track_id, payload.position, payload.duration, payload.at)
    except PlaybackTrackNotFound:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Track not found"})
    except PlaybackWriteError as exc:
        raise HTTPException(status_code=409, detail={"code": "PLAYBACK_WRITE_FAILED", "message": str(exc)})
    status = store.refresh(force=True)
    if status.error:
        # The row is already in the shared database; only the read snapshot is
        # stale, so say so instead of pretending the page is up to date.
        result = {**result, "snapshotError": status.error}
    return result


def _attachment(filename: str) -> str:
    fallback = "".join(ch for ch in filename if ch.isascii() and ch not in '"\\') or "audio"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


def _range_response(path: Path, request: Request, filename: str | None = None) -> StreamingResponse:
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

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Content-Disposition": _attachment(filename) if filename else "inline",
    }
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



@router.get("/mirror/statuses")
def read_mirror_statuses(ids: str = "", collectionId: str | None = None, archivedOnly: bool = False) -> dict[str, Any]:
    if collectionId:
        track_ids = store.track_ids(collectionId, archivedOnly)
        statuses = mirror.statuses(track_ids)
        pending = {"status": "pending", "downloadedBytes": 0, "expectedBytes": 0, "error": None}
        return {track_id: statuses.get(track_id) or dict(pending) for track_id in track_ids}
    track_ids = [value.strip() for value in ids.split(",") if value.strip()]
    return mirror.statuses(track_ids)


@router.get("/collections/{collection_id}/download.zip")
def download_collection_zip(collection_id: str, archivedOnly: bool = False) -> FileResponse:
    tracks = store.track_headers(collection_id, archivedOnly)
    if not tracks:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "合集内没有可下载的曲目"})
    missing = [track["id"] for track in tracks if mirror.local_path(track["id"]) is None]
    if missing:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "MEDIA_NOT_DOWNLOADED",
                "message": f"还有 {len(missing)} 首曲目没有同步到服务器，请先同步合集",
                "unsynced": len(missing),
            },
        )
    detail = store.track_detail(tracks[0]["id"]) or {}
    collection_title = (detail.get("collection") or {}).get("title") or "合集"
    archive = _build_zip(tracks)
    return FileResponse(
        archive,
        media_type="application/zip",
        filename=f"{_safe_name(collection_title)}.zip",
        background=BackgroundTask(_cleanup_archive, archive),
    )


def _safe_name(value: str, limit: int = 120) -> str:
    cleaned = "".join("_" if ch in '/\\:*?"<>|' else ch for ch in value).strip().strip(".")
    return cleaned[:limit] or "audio"


def _build_zip(tracks: list[dict[str, Any]]) -> Path:
    resolved: list[tuple[dict[str, Any], Path]] = []
    for track in tracks:
        path = mirror.local_path(track["id"])
        if path is not None:
            resolved.append((track, path))
    handle, raw_path = tempfile.mkstemp(prefix="polarbear-", suffix=".zip")
    os.close(handle)
    archive = Path(raw_path)
    needed = sum(path.stat().st_size for _, path in resolved)
    free = shutil.disk_usage(archive.parent).free
    if needed and free < needed + 512 * 1024 * 1024:
        archive.unlink(missing_ok=True)
        raise HTTPException(
            status_code=409,
            detail={
                "code": "MEDIA_DISK_SPACE",
                "message": f"打包需要 {needed / 1073741824:.1f} GB，系统盘剩余 {free / 1073741824:.1f} GB",
            },
        )
    used: set[str] = set()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED, allowZip64=True) as bundle:
        for track, path in resolved:
            suffix = path.suffix or ""
            stem = _safe_name(track["displayName"] or track["filename"] or track["id"])
            if stem.lower().endswith(suffix.lower()) and suffix:
                stem = stem[: -len(suffix)]
            name = f"{track['trackNumber']:03d} {stem}{suffix}" if track["trackNumber"] else f"{stem}{suffix}"
            candidate = name
            index = 2
            while candidate in used:
                candidate = f"{name.rsplit('.', 1)[0]} ({index}).{name.rsplit('.', 1)[1]}" if "." in name else f"{name} ({index})"
                index += 1
            used.add(candidate)
            bundle.write(path, arcname=candidate)
    return archive


def _cleanup_archive(archive: Path) -> None:
    archive.unlink(missing_ok=True)


@router.get("/mirror/tracks/{track_id}/status")
def read_track_mirror_status(track_id: str) -> dict[str, Any]:
    status = mirror.track_status(track_id)
    if status is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Track not found"})
    return status

class SyncRequest(BaseModel):
    trackIds: list[str] = []


@router.post("/mirror/sync")
def sync_selected_tracks(payload: SyncRequest) -> dict[str, Any]:
    return mirror.sync_many(payload.trackIds)


@router.post("/collections/{collection_id}/sync")
def sync_collection_tracks(collection_id: str, archivedOnly: bool = False) -> dict[str, Any]:
    ids = store.track_ids(collection_id, archivedOnly)
    if not ids:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "合集内没有可同步的曲目"})
    return mirror.sync_many(ids)


@router.get("/collections/{collection_id}/track-ids")
def read_collection_track_ids(collection_id: str, archivedOnly: bool = False) -> dict[str, Any]:
    ids = store.track_ids(collection_id, archivedOnly)
    return {"ids": ids, "total": len(ids)}


@router.get("/tracks/{track_id}/download")
def download_track(track_id: str, request: Request) -> StreamingResponse:
    """Download a track to the browser: local copy when mirrored, else proxy the URL."""
    source = store.track_source(track_id)
    if source is None or source["kind"] is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "曲目没有可下载的音频"})
    filename = source["filename"] or source["displayName"] or f"{track_id}.audio"
    path = mirror.local_path(track_id)
    if path is not None:
        return _range_response(path, request, filename)
    if source["kind"] == "external":
        return _proxy_download(source["value"], filename)
    error = mirror.track_error(track_id)
    message = error or "曲目还没有同步到服务器，请先同步再下载"
    raise HTTPException(status_code=409, detail={"code": "MEDIA_NOT_DOWNLOADED", "message": message})


def _proxy_download(url: str, filename: str) -> StreamingResponse:
    if urlsplit(url).scheme not in {"http", "https"}:
        raise HTTPException(status_code=409, detail={"code": "MEDIA_UNREACHABLE", "message": "曲目的网络地址无效"})
    try:
        response = urlopen(UrlRequest(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}), timeout=60)
    except Exception as exc:  # noqa: BLE001 - surfaced to the client
        raise HTTPException(status_code=502, detail={"code": "MEDIA_UNREACHABLE", "message": f"下载失败：{exc}"})
    headers = {"Content-Disposition": _attachment(filename)}
    length = response.headers.get("Content-Length")
    if length:
        headers["Content-Length"] = length

    def chunks() -> Iterator[bytes]:
        with response:
            while True:
                block = response.read(256 * 1024)
                if not block:
                    break
                yield block

    content_type = response.headers.get("Content-Type") or "application/octet-stream"
    return StreamingResponse(chunks(), media_type=content_type, headers=headers)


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


COVER_CACHE_HEADERS = {"Cache-Control": "public, max-age=604800"}


@router.get("/covers/{collection_id}")
def read_cover(collection_id: str) -> FileResponse:
    path = store.cover_file(collection_id)
    if path is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Cover not found"})
    return FileResponse(path, headers=COVER_CACHE_HEADERS)


@router.get("/cover")
def read_cover_by_path(path: str) -> FileResponse:
    resolved = store.cover_by_path(path)
    if resolved is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Cover not found"})
    return FileResponse(resolved, headers=COVER_CACHE_HEADERS)


app = FastAPI(title="PolarBear Library API", version="0.1.0")
app.include_router(router)
app.include_router(ai_router)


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
    initialize_ai(store, mirror)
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
        for name in ("app.js", "styles.css", "ai.js"):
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
            html = html.replace("./ai.js", f"./ai.js?v={version}")
            html = html.replace("./styles.css", f"./styles.css?v={version}")
            headers = dict(NO_STORE)
            # One-shot cleanup of any copy an older deploy left in the browser
            # cache. Chrome honours this; Safari ignores it harmlessly.
            headers["Clear-Site-Data"] = '"cache"'
            return Response(content=html, media_type="text/html", headers=headers)
        content = path.read_bytes()
        return Response(content=content, media_type=media_type, headers=NO_STORE)


app.mount("/", WebClient(directory=WEB_DIR, html=True), name="web")


def _serve_under_prefix(library_app: FastAPI, prefix: str) -> Starlette:
    """Serve the API and the web client under a URL prefix such as ``/polarbear``.

    tailscale serve forwards the whole path to this process and does not strip
    the prefix, so the prefix is stripped here instead: ``Mount`` hands the child
    app a prefix-less path, which keeps every route in this module (``/v1/...``
    and the web client on ``/``) exactly as it is in root mode. The two redirect
    routes cover the bare URLs -- ``<prefix>`` without a slash (the static files
    mount only matches ``<prefix>/...``) and ``/``, which is what the old
    port-8444 bookmark points at. Anything else does not match and is a 404.

    A Starlette parent does not run a mounted app's lifespan, so the child's
    startup handlers (snapshot, media mirror, AI queue) are handed over here.
    """

    async def to_client(_: Request) -> RedirectResponse:
        return RedirectResponse(url=f"{prefix}/", status_code=301)

    return Starlette(
        routes=[Route("/", to_client), Route(prefix, to_client), Mount(prefix, app=library_app)],
        lifespan=library_app.router.lifespan_context,
    )


BASE_PATH = os.environ.get("BASE_PATH", "").strip().rstrip("/")
if BASE_PATH and not BASE_PATH.startswith("/"):
    BASE_PATH = f"/{BASE_PATH}"
if BASE_PATH:
    app = _serve_under_prefix(app, BASE_PATH)
