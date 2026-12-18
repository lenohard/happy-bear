"""Refresh Baidu Netdisk and RSS collections in the iOS library database.

The iCloud `library.sqlite` file is the single source of truth shared by the iOS
app and this server, so refreshing a collection writes the same track rows the
iOS app would create, then hands the store a fresh snapshot. Keeping one
database is what lets the web client and iOS stay in sync.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
import json
import logging
import sqlite3
import subprocess
from typing import Any
import uuid
import xml.etree.ElementTree as ET
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from .library import LibraryStore
from .library_source import connect_source

logger = logging.getLogger(__name__)

LIST_URL = "https://pan.baidu.com/rest/2.0/xpan/file"
PAGE_SIZE = 1000
AUDIO_EXT = {"mp3", "m4a", "m4b", "aac", "flac", "wav", "opus", "ogg"}
VIDEO_EXT = {"mp4", "mkv", "mov", "webm"}
PLAYABLE_EXT = AUDIO_EXT | VIDEO_EXT


class CollectionRefreshError(RuntimeError):
    """Refresh could not complete; surfaced to the client as a 409."""


class CollectionNotFound(CollectionRefreshError):
    """The requested collection no longer exists in the library."""


class UnsupportedCollection(CollectionRefreshError):
    """Collection source has no refreshable feed (ebook, local upload)."""


def _now() -> str:
    stamp = datetime.now(timezone.utc)
    return stamp.strftime("%Y-%m-%d %H:%M:%S.") + f"{stamp.microsecond // 1000:03d}"


def _extension(filename: str) -> str:
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def _media_kind(filename: str) -> str:
    return "video" if _extension(filename) in VIDEO_EXT else "audio"


def _connect(store: LibraryStore) -> sqlite3.Connection:
    """Open the iCloud source database, materialising it first if evicted.

    `connect_source` downloads an evicted placeholder and turns SQLite I/O
    failures into a readable message, so an unreadable library surfaces as a
    409 with an explanation instead of a bare 500.
    """
    try:
        return connect_source(store.source)
    except (RuntimeError, sqlite3.Error) as exc:
        raise CollectionRefreshError(str(exc)) from exc


# ---------------------------------------------------------------- Baidu Netdisk


def list_baidu_directory(client, path: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    start = 0
    while True:
        query = urlencode(
            {
                "method": "list",
                "dir": path,
                "start": str(start),
                "limit": str(PAGE_SIZE),
                "access_token": client.access_token(),
            }
        )
        request = Request(f"{LIST_URL}?{query}", headers={"User-Agent": "pan.baidu.com"})
        try:
            with urlopen(request, timeout=60) as response:
                payload = json.loads(response.read())
        except CollectionRefreshError:
            raise
        except Exception as exc:  # noqa: BLE001 - network/JSON failure
            raise CollectionRefreshError(f"百度列目录失败：{exc}") from exc
        errno = payload.get("errno")
        if errno != 0:
            raise CollectionRefreshError(f"百度列目录失败（errno {errno}）：{payload.get('errmsg') or '未知错误'}")
        page = payload.get("list") or []
        entries.extend(page)
        if len(page) < PAGE_SIZE:
            return entries
        start += PAGE_SIZE


def _normalized_base(filename: str) -> str:
    head, _, _ = filename.rpartition(".")
    return (head or filename).lower()


def _matching_desc(entry: dict[str, Any], desc_map: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
    candidates = desc_map.get(_normalized_base(str(entry.get("server_filename") or ""))) or []
    if not candidates:
        return None
    directory = str(entry.get("path") or "").rpartition("/")[0]
    for candidate in candidates:
        if str(candidate.get("path") or "").rpartition("/")[0] == directory:
            return candidate
    return candidates[0]


def _read_desc_matches(client, entries: list[dict[str, Any]], desc_map: dict[str, list[dict[str, Any]]]) -> dict[str, str]:
    pending: list[str] = []
    for entry in entries:
        match = _matching_desc(entry, desc_map)
        if match and match["path"] not in pending:
            pending.append(str(match["path"]))
    if not pending:
        return {}

    def read(path: str) -> tuple[str, str | None]:
        try:
            with client.open(path, 0) as response:
                return path, response.read().decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001 - descriptions are optional
            logger.warning("failed to read Baidu description: %s", path, exc_info=True)
            return path, None

    texts: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="polarbear-desc") as pool:
        for path, text in pool.map(read, pending):
            if text is not None:
                texts[path] = text
    return texts


def _insert_track(
    conn: sqlite3.Connection,
    collection_id: str,
    *,
    display_name: str,
    filename: str,
    location_type: str,
    location_payload: dict[str, Any],
    file_size: int,
    track_number: int,
    checksum: str | None,
    metadata: dict[str, str] | None,
) -> None:
    conn.execute(
        """
        INSERT INTO tracks (
            id, collection_id, display_name, filename,
            location_type, location_payload, file_size, duration, track_number,
            checksum, metadata_json, media_kind,
            is_favorite, favorited_at, character_count, chapter, is_archived
        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 0, NULL, NULL, NULL, 0)
        """,
        (
            str(uuid.uuid4()).upper(),
            collection_id,
            display_name,
            filename,
            location_type,
            json.dumps(location_payload, ensure_ascii=False, separators=(",", ":")),
            file_size,
            track_number,
            checksum,
            json.dumps(metadata, ensure_ascii=False, separators=(",", ":")) if metadata else None,
            _media_kind(filename),
        ),
    )


def _refresh_baidu(conn: sqlite3.Connection, client, collection: sqlite3.Row) -> int:
    payload = json.loads(collection["source_payload"] or "{}")
    folder = payload.get("folderPath")
    if not isinstance(folder, str) or not folder:
        raise UnsupportedCollection("合集缺少百度目录路径")
    entries = list_baidu_directory(client, folder)

    known: set[str] = set()
    for row in conn.execute(
        "SELECT location_payload FROM tracks WHERE collection_id=? AND location_type='baidu'",
        (collection["id"],),
    ):
        try:
            path = json.loads(row["location_payload"] or "{}").get("path")
        except json.JSONDecodeError:
            continue
        if isinstance(path, str):
            known.add(path)

    files = [
        entry
        for entry in entries
        if not entry.get("isdir") and _extension(str(entry.get("server_filename") or "")) in PLAYABLE_EXT
    ]
    new_entries = [entry for entry in files if str(entry.get("path")) not in known]
    if not new_entries:
        return 0

    desc_map: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        if not entry.get("isdir") and _extension(str(entry.get("server_filename") or "")) == "desc":
            desc_map.setdefault(_normalized_base(str(entry.get("server_filename") or "")), []).append(entry)
    descriptions = _read_desc_matches(client, new_entries, desc_map)

    start_number = int(
        conn.execute(
            "SELECT COALESCE(MAX(track_number), 0) FROM tracks WHERE collection_id=?",
            (collection["id"],),
        ).fetchone()[0]
    ) + 1

    for offset, entry in enumerate(new_entries):
        filename = str(entry.get("server_filename") or "")
        metadata: dict[str, str] = {}
        match = _matching_desc(entry, desc_map)
        if match:
            text = (descriptions.get(str(match["path"])) or "").strip()
            if text:
                metadata["description"] = text
        _insert_track(
            conn,
            collection["id"],
            display_name=filename,
            filename=filename,
            location_type="baidu",
            location_payload={"fsId": entry.get("fs_id"), "path": str(entry.get("path") or "")},
            file_size=int(entry.get("size") or 0),
            track_number=start_number + offset,
            checksum=entry.get("md5"),
            metadata=metadata or None,
        )
    return len(new_entries)


# -------------------------------------------------------------------------- RSS


def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _text(element: ET.Element) -> str:
    return "".join(element.itertext()).strip()


def _parse_date(value: str) -> datetime | None:
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        parsed = None
    if parsed is not None:
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _https(url: str) -> str:
    return "https://" + url[len("http://"):] if url.startswith("http://") else url


def parse_feed(data: bytes) -> list[dict[str, Any]]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise CollectionRefreshError(f"RSS 解析失败：{exc}") from exc

    items: list[dict[str, Any]] = []
    for element in root.iter():
        if _localname(element.tag) != "item":
            continue
        title = ""
        description = ""
        pub_date: datetime | None = None
        guid: str | None = None
        enclosure_url: str | None = None
        enclosure_length = 0
        for child in element:
            name = _localname(child.tag)
            if name == "enclosure":
                candidate = _https(child.attrib.get("url") or "")
                if candidate and _extension(urlsplit(candidate).path) in PLAYABLE_EXT:
                    enclosure_url = candidate
                    try:
                        enclosure_length = int(child.attrib.get("length") or 0)
                    except ValueError:
                        enclosure_length = 0
            elif name == "title":
                title = _text(child)
            elif name == "description":
                description = _text(child)
            elif name == "pubdate":
                pub_date = _parse_date(_text(child))
            elif name == "guid":
                guid = _text(child) or None
        if not enclosure_url:
            continue
        items.append(
            {
                "title": title or "Untitled Episode",
                "description": description or None,
                "url": enclosure_url,
                "length": enclosure_length,
                "pubDate": pub_date,
                "guid": guid,
            }
        )
    if not items:
        raise CollectionRefreshError("RSS 中没有可播放的音频条目")
    return items


def _download(url: str, attempts: int = 4) -> bytes:
    """Fetch a feed, resuming truncated responses.

    Large podcast feeds routinely die mid-body (`IncompleteRead`, or a TLS EOF
    from the CDN). A range resume keeps the bytes already received, but only
    when the server echoes the requested offset back in `Content-Range` —
    otherwise the response restarts from zero.
    """
    data = bytearray()
    last: Exception | None = None
    headers = {
        "User-Agent": "PolarBear/1.0",
        "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.8",
        "Accept-Encoding": "identity",
        "Connection": "close",
    }
    for _ in range(attempts):
        request_headers = dict(headers)
        if data:
            request_headers["Range"] = f"bytes={len(data)}-"
        try:
            with urlopen(Request(url, headers=request_headers), timeout=60) as response:
                total: int | None = None
                content_range = response.headers.get("Content-Range") or ""
                if data:
                    if response.status != 206 or not content_range.startswith(f"bytes {len(data)}-"):
                        data.clear()
                        continue
                    try:
                        total = int(content_range.rsplit("/", 1)[-1])
                    except ValueError:
                        total = None
                elif response.headers.get("Content-Length"):
                    try:
                        total = int(response.headers["Content-Length"])
                    except ValueError:
                        total = None
                while True:
                    block = response.read(65536)
                    if not block:
                        break
                    data.extend(block)
        except IncompleteRead as exc:
            data.extend(exc.partial or b"")
            last = exc
        except Exception as exc:  # noqa: BLE001 - retried below
            last = exc
            continue
        if total is None or len(data) >= total:
            return bytes(data)
        last = IncompleteRead(bytes(data), total - len(data))
    raise CollectionRefreshError(f"RSS 下载失败（{len(data)} 字节后中断）：{last}") from last


CURL = "/usr/bin/curl"


def _download_with_curl(url: str) -> bytes:
    """Fallback for CDNs that reject Python's TLS handshake.

    libsyn and firstory feeds answer `curl` normally but drop Python's
    connection with `SSL: UNEXPECTED_EOF_WHILE_READING`.
    """
    if urlsplit(url).scheme not in {"http", "https"}:
        raise CollectionRefreshError(f"不支持的 RSS 地址：{url}")
    result = subprocess.run(
        [CURL, "-fsSL", "--max-time", "180", "--retry", "2", "--retry-delay", "1", "--compressed",
         "-A", "PolarBear/1.0", url],
        capture_output=True,
        timeout=200,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "ignore").strip() or f"curl 退出码 {result.returncode}"
        raise CollectionRefreshError(f"RSS 下载失败：{detail}")
    return result.stdout


def _load_items(url: str) -> list[dict[str, Any]]:
    """Download and parse a feed, falling back to curl when the body is unusable.

    A truncated response without `Content-Length` looks like a clean EOF, so the
    parse result decides whether the download can be trusted.
    """
    errors: list[Exception] = []
    for loader in (_download, _download_with_curl):
        for _ in range(2):
            try:
                return parse_feed(loader(url))
            except CollectionRefreshError as exc:
                errors.append(exc)
    raise errors[-1] if errors else CollectionRefreshError("RSS 解析失败")


def _refresh_rss(conn: sqlite3.Connection, collection: sqlite3.Row) -> int:
    payload = json.loads(collection["source_payload"] or "{}")
    feed_url = payload.get("feedUrl")
    if not isinstance(feed_url, str) or not feed_url:
        raise UnsupportedCollection("合集缺少 RSS 地址")
    items = _load_items(_https(feed_url))
    known: set[str] = set()
    for row in conn.execute(
        "SELECT location_payload FROM tracks WHERE collection_id=? AND location_type='external'",
        (collection["id"],),
    ):
        try:
            url = json.loads(row["location_payload"] or "{}").get("url")
        except json.JSONDecodeError:
            continue
        if isinstance(url, str):
            known.add(url)

    new_items = [item for item in items if item["url"] not in known]
    if not new_items:
        return 0
    new_items.sort(key=lambda item: (item["pubDate"] is None, item["pubDate"] or datetime.min.replace(tzinfo=timezone.utc)))

    start_number = int(
        conn.execute(
            "SELECT COALESCE(MAX(track_number), 0) FROM tracks WHERE collection_id=?",
            (collection["id"],),
        ).fetchone()[0]
    ) + 1

    for offset, item in enumerate(new_items):
        metadata: dict[str, str] = {}
        if item["pubDate"] is not None:
            metadata["pubDate"] = item["pubDate"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if item["description"]:
            metadata["description"] = item["description"]
        filename = urlsplit(item["url"]).path.rsplit("/", 1)[-1] or f"episode-{start_number + offset}"
        _insert_track(
            conn,
            collection["id"],
            display_name=item["title"],
            filename=filename,
            location_type="external",
            location_payload={"url": item["url"]},
            file_size=int(item["length"] or 0),
            track_number=start_number + offset,
            checksum=item["guid"],
            metadata=metadata or None,
        )
    return len(new_items)


# ----------------------------------------------------------------------- public


def refresh(store: LibraryStore, client, collection_id: str) -> dict[str, Any]:
    """Add newly published tracks to one collection and refresh the snapshot."""
    conn = _connect(store)
    try:
        collection = conn.execute(
            "SELECT id, title, source_type, source_payload FROM collections WHERE id=?",
            (collection_id,),
        ).fetchone()
        if collection is None:
            raise CollectionNotFound("合集不存在")

        source_type = str(collection["source_type"] or "")
        if source_type == "baiduNetdisk":
            added = _refresh_baidu(conn, client, collection)
        elif source_type == "rss":
            added = _refresh_rss(conn, collection)
        else:
            raise UnsupportedCollection(f"这个合集来源不支持刷新：{source_type or '未知'}")

        stamp = _now()
        conn.execute("UPDATE collections SET updated_at=? WHERE id=?", (stamp, collection_id))
        if source_type == "rss":
            conn.execute("UPDATE collections SET last_rss_check_date=? WHERE id=?", (stamp, collection_id))
        conn.commit()
        total = int(
            conn.execute("SELECT COUNT(*) FROM tracks WHERE collection_id=?", (collection_id,)).fetchone()[0]
        )
        logger.info("collection refreshed: %s (%s) +%d tracks", collection["title"], source_type, added)
        return {"collectionId": collection_id, "sourceType": source_type, "added": added, "total": total}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()