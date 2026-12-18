"""Make iCloud SQLite files local before opening them.

macOS may evict an iCloud file while leaving its name and logical size intact.
SQLite then reports SQLITE_IOERR_READ when it tries to read the placeholder,
and plain `stat()`/`open()` can fail with EDEADLK ("Resource deadlock avoided")
while the file is still a placeholder -- `Path.exists()` raises instead of
returning False in that state, so every stat here goes through `_stat`.
"""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time

# UF_DATALESS from Darwin's sys/stat.h; Python's stat module does not expose it.
_UF_DATALESS = 0x40000000
_download_lock = threading.Lock()
_RETRY_INTERVAL = 5.0


def _stat(path: Path) -> os.stat_result | None:
    try:
        return path.stat()
    except OSError:
        return None


def _is_dataless(path: Path) -> bool:
    """True when the file is listed but its contents are not on this Mac."""
    stat_result = _stat(path)
    return bool(stat_result and getattr(stat_result, "st_flags", 0) & _UF_DATALESS)


def _readable(path: Path) -> bool:
    """True when SQLite can actually read the database header and schema."""
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return True
    except (sqlite3.Error, OSError):
        return False
    finally:
        if conn is not None:
            conn.close()


def _request_download(item: Path, remaining: float) -> None:
    try:
        result = subprocess.run(
            ["/usr/bin/brctl", "download", str(item)],
            capture_output=True,
            timeout=min(10, remaining),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("无法请求 iCloud 下载书库，请确认 iCloud 在线后重试") from exc
    if result.returncode != 0:
        raise RuntimeError("iCloud 书库下载请求失败，请确认 iCloud 在线后重试")


def ensure_local_database(path: Path, *, timeout_seconds: float = 60) -> None:
    """Download evicted database/sidecar files, with a bounded wait."""
    if _stat(path) is None:
        raise RuntimeError(f"找不到书库数据库：{path}")
    with _download_lock:
        candidates = [Path(f"{path}{suffix}") for suffix in ("", "-wal", "-shm")]
        pending = [item for item in candidates if _is_dataless(item)]
        if pending:
            if sys.platform != "darwin":
                raise RuntimeError("书库文件尚未下载到本机，请先下载 iCloud 书库后重试")
            deadline = time.monotonic() + timeout_seconds
            for item in pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("等待 iCloud 下载书库超时，请确认 iCloud 在线后重试")
                _request_download(item, remaining)
            requested_at = time.monotonic()
            while any(_is_dataless(item) for item in pending):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("等待 iCloud 下载书库超时，请确认 iCloud 在线后重试")
                if time.monotonic() - requested_at >= _RETRY_INTERVAL:
                    for item in pending:
                        if _is_dataless(item):
                            _request_download(item, remaining)
                    requested_at = time.monotonic()
                time.sleep(min(0.5, remaining))
        if not _readable(path):
            raise RuntimeError("iCloud 书库暂时无法读取（文件尚未下载到本机），请确认 iCloud 已登录且同步正常后重试")


def connect_source(path: Path) -> sqlite3.Connection:
    """Open an existing source database only after its contents are local."""
    ensure_local_database(path)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 15000")
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return conn
    except sqlite3.OperationalError as exc:
        if conn is not None:
            conn.close()
        if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) == sqlite3.SQLITE_IOERR:
            raise RuntimeError("iCloud 书库暂时无法读取，请确认书库已下载到本机且 iCloud 同步正常后重试") from exc
        raise
    except BaseException:
        if conn is not None:
            conn.close()
        raise
