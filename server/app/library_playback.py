"""Write web playback progress back into the shared iOS library database.

The iCloud `library.sqlite` file is the single source of truth shared by the iOS
app and this server (see `app.collection_refresh`), so web progress is written
into the same `playback_states` rows the iOS app writes. iCloud Drive then
carries the file to the phone, and the app picks the new position up the next
time it reads the collection.

Conflict rule: last write wins on `updated_at`, and a write is only applied when
it is newer than the row already there. A stale browser tab (or a phone that
listened later) therefore keeps its progress instead of being overwritten by an
older position.

`updated_at` uses the exact format the iOS app reads back
(`yyyy-MM-dd HH:mm:ss.SSS`, UTC) — `GRDBDatabaseManager.sqliteDateFormatter`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import sqlite3
from typing import Any

from .library import LibraryStore
from .library_source import connect_source

logger = logging.getLogger(__name__)

# The client's clock is trusted only inside this window; anything else falls
# back to the server clock so a wrong device time cannot pin progress in the
# future (which would make every later write look stale).
CLOCK_SKEW = timedelta(hours=24)


class PlaybackTrackNotFound(LookupError):
    """The track is not in the library."""


class PlaybackWriteError(RuntimeError):
    """The shared database could not be written."""


def _format(moment: datetime) -> str:
    stamp = moment.astimezone(timezone.utc)
    return stamp.strftime("%Y-%m-%d %H:%M:%S.") + f"{stamp.microsecond // 1000:03d}"


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("T", " ")
    if text.endswith("Z"):
        text = text[:-1]
    for pattern in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, pattern).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _resolve_stamp(at_ms: Any) -> datetime:
    now = datetime.now(timezone.utc)
    if isinstance(at_ms, (int, float)) and not isinstance(at_ms, bool):
        try:
            candidate = datetime.fromtimestamp(float(at_ms) / 1000, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return now
        if abs(candidate - now) <= CLOCK_SKEW:
            return candidate
    return now


def _playback(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None or row["position"] is None:
        return None
    return {
        "position": float(row["position"] or 0),
        "duration": None if row["duration"] is None else float(row["duration"]),
        "updatedAt": row["updated_at"],
    }


def save_playback(
    store: LibraryStore,
    track_id: str,
    position: float,
    duration: float | None = None,
    at_ms: Any = None,
) -> dict[str, Any]:
    """Store one track's progress; returns `{"applied": bool, "playback": {...}}`."""
    try:
        clean_position = max(0.0, float(position))
    except (TypeError, ValueError):
        raise PlaybackWriteError("播放位置无效") from None
    clean_duration: float | None
    try:
        clean_duration = None if duration is None else max(0.0, float(duration))
    except (TypeError, ValueError):
        clean_duration = None

    try:
        conn = connect_source(store.source)
    except (RuntimeError, sqlite3.Error) as exc:
        raise PlaybackWriteError(str(exc)) from exc

    try:
        track = conn.execute("SELECT id, collection_id FROM tracks WHERE id = ?", (track_id,)).fetchone()
        if track is None:
            raise PlaybackTrackNotFound(track_id)
        collection_id = str(track["collection_id"])

        stamp = _resolve_stamp(at_ms)
        existing = conn.execute(
            "SELECT position, duration, updated_at FROM playback_states WHERE track_id = ?",
            (track_id,),
        ).fetchone()
        current = _parse(existing["updated_at"]) if existing is not None else None
        if current is not None and current >= stamp:
            # Something else (the phone, or a fresher tab) already wrote a newer
            # position: keep it and hand it back so the client can adopt it.
            return {"applied": False, "playback": _playback(existing)}

        if clean_duration is None and existing is not None:
            clean_duration = None if existing["duration"] is None else float(existing["duration"])

        conn.execute(
            """
            INSERT OR REPLACE INTO playback_states (
                track_id, collection_id, position, duration, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (track_id, collection_id, clean_position, clean_duration, _format(stamp)),
        )
        # Same side effect the iOS app applies when it saves progress, so the
        # collection's "last played" stays consistent on both clients.
        conn.execute(
            "UPDATE collections SET last_played_track_id = ?, updated_at = ? WHERE id = ?",
            (track_id, _format(stamp), collection_id),
        )
        conn.commit()
        saved = conn.execute(
            "SELECT position, duration, updated_at FROM playback_states WHERE track_id = ?",
            (track_id,),
        ).fetchone()
        logger.info("playback saved: %s @ %.1fs", track_id, clean_position)
        return {"applied": True, "playback": _playback(saved)}
    except PlaybackTrackNotFound:
        conn.rollback()
        raise
    except Exception as exc:  # noqa: BLE001 - never surface a bare 500 to the client
        conn.rollback()
        if isinstance(exc, sqlite3.Error):
            raise PlaybackWriteError(f"写入播放进度失败：{exc}") from exc
        raise
    finally:
        conn.close()
