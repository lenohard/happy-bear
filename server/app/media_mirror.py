"""Optional local mirror for Baidu audio files.

The library database is owned by the iOS app and this server's collection
refresh; the mirror only owns its manifest and media files, so downloading or
deleting audio never changes library rows.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .library import LibraryStore

logger = logging.getLogger(__name__)

DEFAULT_ROOT = Path(__file__).parent.parent / "data" / "media"
TOKEN_PATH = Path.home() / "Library/Application Support/PolarBear/credentials/baidu-token.json"
DOWNLOAD_URL = "https://d.pcs.baidu.com/rest/2.0/pcs/file"


class BaiduClient:
    def __init__(self) -> None:
        self.token_path = Path(os.environ.get("POLARBEAR_BAIDU_TOKEN_FILE") or TOKEN_PATH).expanduser()
        self.client_id = os.environ.get("BAIDU_CLIENT_ID", "").strip()
        self.client_secret = os.environ.get("BAIDU_CLIENT_SECRET", "").strip()
        self._lock = threading.Lock()
        self._token: dict | None = None

    def _load(self) -> dict:
        if self._token is None:
            try:
                self._token = json.loads(self.token_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"找不到百度登录令牌：{self.token_path}") from exc
        return self._token

    def _save(self, token: dict) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(json.dumps(token), encoding="utf-8")
        self.token_path.chmod(0o600)
        self._token = token

    def access_token(self) -> str:
        with self._lock:
            token = self._load()
            received = float(token.get("receivedAt") or 0)
            expires = float(token.get("expiresIn") or 0)
            if token.get("accessToken") and received + max(0, expires - 60) * 1000 > time.time() * 1000:
                return str(token["accessToken"])
            refresh = token.get("refreshToken")
            if not refresh or not self.client_id or not self.client_secret:
                raise RuntimeError("百度登录已过期；设置 BAIDU_CLIENT_ID/BAIDU_CLIENT_SECRET 后重试")
            body = urlencode({
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }).encode()
            request = Request("https://openapi.baidu.com/oauth/2.0/token", data=body, method="POST", headers={"Content-Type": "application/x-www-form-urlencoded"})
            try:
                with urlopen(request, timeout=30) as response:
                    payload = json.loads(response.read())
            except Exception as exc:
                raise RuntimeError(f"百度令牌刷新失败：{exc}") from exc
            if not payload.get("access_token"):
                raise RuntimeError(payload.get("error_description") or payload.get("error") or "百度令牌刷新失败")
            updated = {
                "accessToken": payload["access_token"],
                "expiresIn": payload.get("expires_in", 2592000),
                "refreshToken": payload.get("refresh_token") or refresh,
                "scope": payload.get("scope"),
                "receivedAt": int(time.time() * 1000),
            }
            self._save(updated)
            return str(updated["accessToken"])

    def open(self, path: str, start: int = 0):
        query = urlencode({"method": "download", "access_token": self.access_token(), "path": path})
        headers = {"User-Agent": "pan.baidu.com"}
        if start > 0:
            headers["Range"] = f"bytes={start}-"
        return urlopen(Request(f"{DOWNLOAD_URL}?{query}", headers=headers), timeout=60)


class MediaMirror:
    def __init__(self, store: LibraryStore) -> None:
        configured = os.environ.get("POLARBEAR_MEDIA_ROOT")
        self.root = Path(configured).expanduser() if configured else DEFAULT_ROOT
        self.audio_root = self.root / "audio"
        manifest = os.environ.get("POLARBEAR_MEDIA_MANIFEST")
        self.db_path = Path(manifest).expanduser() if manifest else DEFAULT_ROOT / "manifest.sqlite"
        self.store = store
        self.client = BaiduClient()
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="polarbear-download")
        self._active: set[str] = set()
        self._lock = threading.RLock()

    def initialize(self) -> None:
        self.audio_root.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS media_files (
                track_id TEXT PRIMARY KEY, baidu_path TEXT NOT NULL, local_path TEXT NOT NULL,
                expected_bytes INTEGER, checksum TEXT, status TEXT NOT NULL DEFAULT 'pending',
                downloaded_bytes INTEGER NOT NULL DEFAULT 0, error TEXT, updated_at REAL NOT NULL
            )""")
            db.commit()
        self._sync_manifest()

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    def _relative_path(self, track: dict) -> str:
        suffix = Path(str(track.get("filename") or "audio.bin")).suffix.lower() or ".bin"
        return f"audio/{track['collection_id']}/{track['id']}{suffix}"

    def _sync_manifest(self) -> None:
        now = time.time()
        with self._db() as db:
            for track in self.store.baidu_tracks():
                db.execute(
                    "INSERT INTO media_files(track_id,baidu_path,local_path,expected_bytes,checksum,updated_at) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(track_id) DO UPDATE SET baidu_path=excluded.baidu_path, expected_bytes=excluded.expected_bytes, checksum=excluded.checksum",
                    (track["id"], track["baidu_path"], self._relative_path(track), track.get("file_size"), track.get("checksum"), now),
                )
            db.commit()

    def status(self) -> dict:
        with self._db() as db:
            row = db.execute("SELECT COUNT(*) total, SUM(status='complete') complete, SUM(status='failed') failed, COALESCE(SUM(expected_bytes),0) total_bytes, COALESCE(SUM(CASE WHEN status='complete' THEN expected_bytes ELSE 0 END),0) complete_bytes FROM media_files").fetchone()
        usage = shutil.disk_usage(self.root)
        total_bytes = int(row["total_bytes"] or 0)
        complete_bytes = int(row["complete_bytes"] or 0)
        remaining_bytes = max(0, total_bytes - complete_bytes)
        return {
            "root": str(self.root), "configured": self.root.exists(),
            "total": int(row["total"] or 0), "complete": int(row["complete"] or 0),
            "failed": int(row["failed"] or 0), "active": len(self._active),
            "totalBytes": total_bytes, "completeBytes": complete_bytes,
            "remainingBytes": remaining_bytes, "freeBytes": usage.free,
            "ready": usage.free >= remaining_bytes,
        }

    def start_all(self) -> dict:
        self._sync_manifest()
        current = self.status()
        if not current["ready"]:
            raise RuntimeError(f"外置硬盘空间不足：需要 {current['remainingBytes']} 字节，可用 {current['freeBytes']} 字节")
        with self._db() as db:
            ids = [row["track_id"] for row in db.execute("SELECT track_id FROM media_files WHERE status != 'complete'").fetchall()]
        for track_id in ids:
            self._submit(track_id)
        return self.status()

    def start_one(self, track_id: str) -> dict:
        self._sync_manifest()
        with self._db() as db:
            row = db.execute("SELECT expected_bytes,status FROM media_files WHERE track_id=?", (track_id,)).fetchone()
        if not row:
            raise KeyError(track_id)
        if row["status"] != "complete" and shutil.disk_usage(self.root).free < int(row["expected_bytes"] or 0):
            raise RuntimeError("外置硬盘空间不足，无法下载这首曲目")
        self._submit(track_id)
        return self.status()

    def track_status(self, track_id: str) -> dict | None:
        self._sync_manifest()
        with self._db() as db:
            row = db.execute(
                "SELECT track_id, status, downloaded_bytes, expected_bytes, error FROM media_files WHERE track_id=?",
                (track_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "trackId": row["track_id"],
            "status": row["status"],
            "downloadedBytes": int(row["downloaded_bytes"] or 0),
            "expectedBytes": int(row["expected_bytes"] or 0),
            "error": row["error"],
        }

    def files(self) -> list[dict]:
        with self._db() as db:
            rows = db.execute(
                "SELECT track_id, local_path, status, downloaded_bytes, expected_bytes, updated_at "
                "FROM media_files WHERE status != 'pending' ORDER BY updated_at DESC"
            ).fetchall()
        result = []
        for row in rows:
            detail = self.store.track_detail(row["track_id"])
            track = detail.get("track") if detail else None
            result.append({
                "trackId": row["track_id"],
                "title": (track or {}).get("displayName") or (track or {}).get("filename") or row["track_id"],
                "filename": (track or {}).get("filename"),
                "collectionTitle": (detail or {}).get("collection", {}).get("title") if detail else None,
                "localPath": row["local_path"],
                "status": row["status"],
                "downloadedBytes": int(row["downloaded_bytes"] or 0),
                "expectedBytes": int(row["expected_bytes"] or 0),
                "updatedAt": row["updated_at"],
            })
        return result

    def delete(self, track_id: str) -> dict:
        with self._lock:
            if track_id in self._active:
                raise RuntimeError("这首曲目正在下载，请稍后再删除")
        with self._db() as db:
            row = db.execute("SELECT local_path FROM media_files WHERE track_id=?", (track_id,)).fetchone()
            if not row:
                raise KeyError(track_id)
            db.execute(
                "UPDATE media_files SET status='pending', downloaded_bytes=0, error=NULL, updated_at=? WHERE track_id=?",
                (time.time(), track_id),
            )
            db.commit()
        target = self.root / row["local_path"]
        if target.parent.resolve() != self.audio_root.resolve() and self.audio_root.resolve() not in target.resolve().parents:
            raise RuntimeError("本地资源路径无效")
        target.unlink(missing_ok=True)
        target.with_suffix(target.suffix + ".part").unlink(missing_ok=True)
        return {"trackId": track_id, "deleted": True}

    def local_path(self, track_id: str) -> Path | None:
        with self._db() as db:
            row = db.execute("SELECT local_path,status FROM media_files WHERE track_id=?", (track_id,)).fetchone()
        if not row or row["status"] != "complete":
            return None
        path = self.root / row["local_path"]
        return path if path.is_file() else None

    def _submit(self, track_id: str) -> None:
        with self._lock:
            if track_id in self._active:
                return
            self._active.add(track_id)
        self.executor.submit(self._download, track_id)

    def _set(self, track_id: str, status: str, downloaded: int | None = None, error: str | None = None) -> None:
        values = [status, downloaded, error, time.time(), track_id]
        with self._db() as db:
            if downloaded is None:
                db.execute("UPDATE media_files SET status=?, error=?, updated_at=? WHERE track_id=?", [status, error, values[3], track_id])
            else:
                db.execute("UPDATE media_files SET status=?, downloaded_bytes=?, error=?, updated_at=? WHERE track_id=?", values)
            db.commit()

    def _download(self, track_id: str) -> None:
        try:
            with self._db() as db:
                row = db.execute("SELECT * FROM media_files WHERE track_id=?", (track_id,)).fetchone()
            if not row:
                return
            target = self.root / row["local_path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            part = target.with_suffix(target.suffix + ".part")
            start = part.stat().st_size if part.exists() else 0
            self._set(track_id, "downloading", start, None)
            response = self.client.open(row["baidu_path"], start)
            if start and getattr(response, "status", 200) != 206:
                response.close()
                start = 0
                part.unlink(missing_ok=True)
                response = self.client.open(row["baidu_path"], 0)
            mode = "ab" if start else "wb"
            downloaded = start
            with response, part.open(mode) as output:
                while True:
                    block = response.read(1024 * 1024)
                    if not block:
                        break
                    output.write(block)
                    downloaded += len(block)
                    if downloaded % (8 * 1024 * 1024) < len(block):
                        self._set(track_id, "downloading", downloaded, None)
            expected = int(row["expected_bytes"] or 0)
            if expected and downloaded != expected:
                raise RuntimeError(f"文件大小不完整：{downloaded}/{expected}")
            os.replace(part, target)
            self._set(track_id, "complete", downloaded, None)
        except Exception as exc:  # noqa: BLE001 - persisted for UI retry
            logger.exception("media download failed: %s", track_id)
            self._set(track_id, "failed", None, str(exc))
        finally:
            with self._lock:
                self._active.discard(track_id)

    def track_error(self, track_id: str) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT error FROM media_files WHERE track_id=?", (track_id,)).fetchone()
        return row["error"] if row else None


def media_type(path: Path) -> str:
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"
