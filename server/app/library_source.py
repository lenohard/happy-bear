"""Make iCloud SQLite files local before opening them.

macOS may evict an iCloud file while leaving its name and logical size intact.
SQLite then reports SQLITE_IOERR_READ when it tries to read the placeholder.
"""

from __future__ import annotations

from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time

# UF_DATALESS from Darwin's sys/stat.h; Python's stat module does not expose it.
_UF_DATALESS = 0x40000000
_download_lock = threading.Lock()


def _is_dataless(path: Path) -> bool:
    return bool(getattr(path.stat(), "st_flags", 0) & _UF_DATALESS)


def ensure_local_database(path: Path, *, timeout_seconds: float = 60) -> None:
    """Download evicted database/sidecar files, with a bounded wait."""
    if not path.is_file():
        raise RuntimeError(f"找不到书库数据库：{path}")
    with _download_lock:
        candidates = [Path(f"{path}{suffix}") for suffix in ("", "-wal", "-shm")]
        pending = [item for item in candidates if item.exists() and _is_dataless(item)]
        if not pending:
            return
        if sys.platform != "darwin":
            raise RuntimeError("书库文件尚未下载到本机，请先下载 iCloud 书库后重试")
        deadline = time.monotonic() + timeout_seconds
        for item in pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("等待 iCloud 下载书库超时，请确认 iCloud 在线后重试")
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
        while any(item.exists() and _is_dataless(item) for item in pending):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("等待 iCloud 下载书库超时，请确认 iCloud 在线后重试")
            time.sleep(min(0.5, remaining))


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
