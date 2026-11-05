"""Offline checks for `app.library_source` (iCloud dataless SQLite) + AiService snapshot gate.

Run: server/.venv/bin/python server/scripts/check_library_source.py [-v]
brctl is never executed (`subprocess.run` patched); only throwaway SQLite files under a temp
dir; no network/LLM/server. The UF_DATALESS bit comes through the `_is_dataless` seam because
`chflags` accepts 0x40000000 yet the kernel drops it, so no real placeholder can be made here.
"""
from __future__ import annotations

import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import library_ai, library_source  # noqa: E402
from app.library import LibraryStatus  # noqa: E402

BRCTL = "/usr/bin/brctl"
UF_DATALESS = 0x40000000
ICLOUD_HINT = "iCloud~com~senaca~audiobookplayer"
CJK = re.compile(r"[\u4e00-\u9fff]")
MODULE = library_source.__name__


def create_db(path: Path, rows: int = 3, *, wal: bool = False) -> sqlite3.Connection | None:
    """Real SQLite file; WAL keeps the returned conn open so -wal/-shm exist on disk."""
    conn = sqlite3.connect(str(path))
    conn.execute(f"PRAGMA journal_mode={'WAL' if wal else 'DELETE'}")
    conn.execute("CREATE TABLE IF NOT EXISTS tracks(id TEXT PRIMARY KEY, title TEXT)")
    conn.executemany("INSERT OR REPLACE INTO tracks VALUES(?, ?)",
                     [(f"t{i}", f"title-{i}") for i in range(rows)])
    conn.commit()
    if not wal:
        conn.close()
    return conn if wal else None


class Clock:
    """Fake `time`: only sleep advances the deadline, so tests never really wait."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def __getattr__(self, name):
        return getattr(time, name)


class Cloud:
    """Fake CloudDocs owning the dataless bits and answering `brctl download`.

    mode: ok (download clears the bit) | late (clears on the 3rd read) | never
          | rc_fail | oserror | hang
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.flagged: set[Path] = set()
        self.calls: list[tuple[list[str], dict]] = []
        self.probed: list[Path] = []
        self.reads: dict[Path, int] = {}
        self.mode = "ok"

    def mark(self, *paths: Path) -> None:
        self.flagged.update(Path(p) for p in paths)

    def targets(self) -> set[Path]:
        return {Path(args[-1]) for args, _ in self.calls}

    def is_dataless(self, path: Path) -> bool:
        item = Path(path)
        self.probed.append(item)
        if item not in self.flagged:
            return False
        if self.mode == "late":
            self.reads[item] = self.reads.get(item, 0) + 1
            if self.reads[item] >= 3:
                self.flagged.discard(item)
                return False
        return True

    def run(self, argv, **kwargs):
        args = list(argv)
        self.calls.append((args, kwargs))
        timeout = kwargs.get("timeout")
        assert len(args) == 3 and args[:2] == [BRCTL, "download"], f"bad brctl call: {args!r}"
        assert ICLOUD_HINT not in str(args[-1]) and str(args[-1]).startswith(str(self.root)), (
            f"brctl outside the temp dir or on the real iCloud source: {args[-1]}"
        )
        assert isinstance(timeout, (int, float)) and 0 < timeout <= 10, f"unbounded timeout: {timeout!r}"
        if self.mode == "oserror":
            raise OSError(2, "No such file or directory: '/usr/bin/brctl'")
        if self.mode == "hang":
            raise subprocess.TimeoutExpired(args, timeout)
        if self.mode == "rc_fail":
            return subprocess.CompletedProcess(args, 1, b"", b"Error: item not found")
        if self.mode == "ok":
            self.flagged.discard(Path(args[-1]))
        return subprocess.CompletedProcess(args, 0, b"", b"")


class SourceCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="happy-bear-libsrc-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cloud = Cloud(self.tmp)
        self.clock = Clock()
        for name, value in (("_is_dataless", self.cloud.is_dataless),
                            ("subprocess.run", self.cloud.run), ("time", self.clock)):
            patch = mock.patch(f"{MODULE}.{name}", value)
            patch.start()
            self.addCleanup(patch.stop)

    def make_db(self, name: str = "library.sqlite", rows: int = 3, *, wal: bool = False) -> Path:
        path = self.tmp / name
        conn = create_db(path, rows, wal=wal)
        if conn is not None:
            self.addCleanup(conn.close)
        return path

    def sidecars(self, path: Path) -> list[Path]:
        return [Path(f"{path}-wal"), Path(f"{path}-shm")]

    def names(self) -> set[str]:
        return {p.name for p in self.tmp.iterdir()}

    def ensure(self, path: Path, **kwargs):
        kwargs.setdefault("timeout_seconds", 5.0)
        return library_source.ensure_local_database(path, **kwargs)


class TestFlagShape(unittest.TestCase):
    """Unpatched `_is_dataless`: the dataless bit alone decides."""

    def test_only_the_dataless_bit_counts(self) -> None:
        self.assertEqual(library_source._UF_DATALESS, UF_DATALESS)
        for flags, expected in ((UF_DATALESS, True), (UF_DATALESS | 0x8000, True), (0x8000, False), (0, False)):
            with self.subTest(flags=hex(flags)):
                path = SimpleNamespace(stat=lambda f=flags: SimpleNamespace(st_flags=f))
                self.assertIs(library_source._is_dataless(path), expected)

class TestLocalFiles(SourceCase):
    def test_local_files_need_no_download(self) -> None:
        path = self.make_db()
        before = path.read_bytes()
        self.assertIsNone(self.ensure(path))
        self.assertEqual(self.cloud.calls, [], "brctl must not run for a local file")
        self.assertEqual(self.cloud.probed, [path], "absent sidecars must not be probed")
        library_source.connect_source(path).close()
        self.assertEqual(path.read_bytes(), before)
        wal_path = self.make_db("wal.sqlite", wal=True)
        wal, shm = self.sidecars(wal_path)
        self.assertTrue(wal.is_file() and shm.is_file(), "WAL sidecars exist while a writer is open")
        self.cloud.probed.clear()
        self.assertIsNone(self.ensure(wal_path))
        self.assertEqual(self.cloud.calls, [])
        self.assertEqual(set(self.cloud.probed), {wal_path, wal, shm})

    def test_connection_is_rw_and_data_survives(self) -> None:
        path = self.make_db()
        conn = library_source.connect_source(path)
        self.assertIsInstance(conn, sqlite3.Connection)
        self.assertIs(conn.row_factory, sqlite3.Row)
        self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 15000)
        self.assertEqual(conn.execute("SELECT title FROM tracks WHERE id='t1'").fetchone()[0], "title-1")
        conn.execute("UPDATE tracks SET title='changed' WHERE id='t0'")
        conn.execute("INSERT INTO tracks VALUES('t9','new')")
        conn.commit()
        conn.close()
        check = sqlite3.connect(str(path))
        self.assertEqual(check.execute("SELECT count(*) FROM tracks").fetchone()[0], 4)
        self.assertEqual(check.execute("SELECT title FROM tracks WHERE id='t0'").fetchone()[0], "changed")
        self.assertEqual(check.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        check.close()
        self.assertEqual(self.cloud.calls, [])


class TestMissingFile(SourceCase):
    def test_nothing_is_created_and_errors_are_clear(self) -> None:
        path = self.tmp / "absent.sqlite"
        before = self.names()
        with self.assertRaises(RuntimeError) as ctx:
            self.ensure(path)
        self.assertIn(str(path), str(ctx.exception))
        self.assertRegex(str(ctx.exception), CJK)
        with self.assertRaises(RuntimeError):
            library_source.connect_source(path)
        self.assertEqual(self.names(), before, "must never create the database")
        self.assertFalse(any("mode=rw" in name for name in self.names()),
                         "a URI without the file: prefix would leave junk files")
        self.assertEqual(self.cloud.calls, [])
        with self.assertRaises(RuntimeError):  # a directory is not a database either
            self.ensure(self.tmp)

    def test_source_removed_after_check_is_not_recreated(self) -> None:
        """TOCTOU guard: connect must use mode=rw, never open-or-create."""
        path = self.make_db()
        with mock.patch.object(library_source, "ensure_local_database", lambda p: p.unlink()):
            with self.assertRaises(sqlite3.OperationalError):
                library_source.connect_source(path)
        self.assertFalse(path.exists(), "a deleted source must not come back as an empty DB")


class TestDatalessRecovery(SourceCase):
    def test_main_database_is_downloaded_then_readable(self) -> None:
        path = self.make_db()
        self.cloud.mark(path)
        self.assertIsNone(self.ensure(path))
        self.assertEqual(self.cloud.targets(), {path})
        self.assertNotIn(path, self.cloud.flagged, "must wait for the bit to clear")
        conn = library_source.connect_source(path)
        titles = [row["title"] for row in conn.execute("SELECT title FROM tracks ORDER BY id")]
        conn.close()
        self.assertEqual(titles, ["title-0", "title-1", "title-2"])
        self.assertEqual(len(self.cloud.calls), 1, "one download per file")

    def test_dataless_sidecars_are_downloaded_too(self) -> None:
        path = self.make_db(wal=True)
        wal, shm = self.sidecars(path)
        self.cloud.mark(wal, shm)
        conn = library_source.connect_source(path)
        self.assertEqual(conn.execute("SELECT count(*) FROM tracks").fetchone()[0], 3)
        conn.close()
        self.assertEqual(self.cloud.targets(), {wal, shm})
        self.assertEqual(self.cloud.flagged, set())

    def test_bit_clearing_late_is_waited_for(self) -> None:
        self.cloud.mode = "late"
        path = self.make_db()
        self.cloud.mark(path)
        self.assertIsNone(self.ensure(path))
        self.assertEqual(len(self.cloud.calls), 1, "download is requested once")
        self.assertTrue(self.clock.sleeps, "must poll until the bit clears")
        self.assertNotIn(path, self.cloud.flagged)


class TestRecoveryFailures(SourceCase):
    def test_download_errors_become_runtime_errors(self) -> None:
        for mode, cause in (("rc_fail", None), ("oserror", OSError), ("hang", subprocess.TimeoutExpired)):
            with self.subTest(mode=mode):
                self.cloud.mode = mode
                self.cloud.calls.clear()
                path = self.make_db(f"bad-{mode}.sqlite")
                self.cloud.mark(path)
                with self.assertRaises(RuntimeError) as ctx:
                    self.ensure(path)
                self.assertRegex(str(ctx.exception), CJK)
                if cause is not None:
                    self.assertIsInstance(ctx.exception.__cause__, cause)
                self.assertEqual(len(self.cloud.calls), 1)

    def test_deadline_is_honoured(self) -> None:
        self.cloud.mode = "never"
        path = self.make_db()
        self.cloud.mark(path)
        start = self.clock.now
        with self.assertRaises(RuntimeError) as ctx:
            self.ensure(path, timeout_seconds=1.0)
        self.assertIn("超时", str(ctx.exception))
        self.assertLessEqual(self.clock.now - start, 1.0, "must honour timeout_seconds")
        self.assertLessEqual(len(self.clock.sleeps), 10, f"busy loop: {self.clock.sleeps}")
        self.assertEqual(len(self.cloud.calls), 1)
        self.cloud.calls.clear()
        zero = self.make_db("zero.sqlite")
        self.cloud.mark(zero)
        with self.assertRaises(RuntimeError):  # no budget left: never request a download
            self.ensure(zero, timeout_seconds=0)
        self.assertEqual(self.cloud.calls, [])


class TestSqliteErrorMapping(SourceCase):
    def _fail_connect(self, error: Exception):
        return mock.patch(f"{MODULE}.sqlite3.connect", side_effect=error)

    @staticmethod
    def _operational(code: int, message: str = "disk I/O error") -> sqlite3.OperationalError:
        exc = sqlite3.OperationalError(message)
        exc.sqlite_errorcode = code
        return exc

    def test_sqlite_errors_are_sorted_by_extended_code(self) -> None:
        ioerr = [sqlite3.SQLITE_IOERR, sqlite3.SQLITE_IOERR_READ, sqlite3.SQLITE_IOERR_SHORT_READ,
                 sqlite3.SQLITE_IOERR_WRITE, sqlite3.SQLITE_IOERR_FSTAT, sqlite3.SQLITE_IOERR_SHMOPEN]
        for code in ioerr:
            with self.subTest(ioerr=code):
                path = self.make_db(f"ioerr-{code}.sqlite")
                with self._fail_connect(self._operational(code)):
                    with self.assertRaises(RuntimeError) as ctx:
                        library_source.connect_source(path)
                message = str(ctx.exception)
                self.assertRegex(message, CJK)
                self.assertTrue(any(w in message for w in ("iCloud", "书库", "下载", "同步", "重试")), message)
                self.assertIsInstance(ctx.exception.__cause__, sqlite3.OperationalError)
        others = [sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
                  sqlite3.SQLITE_READONLY, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT]
        for code in others:
            with self.subTest(other=code):
                path = self.make_db(f"other-{code}.sqlite")
                with self._fail_connect(self._operational(code, "boom")):
                    with self.assertRaises(sqlite3.OperationalError) as ctx:
                        library_source.connect_source(path)
                self.assertEqual(ctx.exception.sqlite_errorcode, code)

    def test_error_without_errorcode_and_corrupt_file_propagate(self) -> None:
        path = self.tmp / "junk.sqlite"
        path.write_bytes(b"not a sqlite database " * 40)
        with self.assertRaises(sqlite3.DatabaseError):
            library_source.connect_source(path)
        real = self.make_db()
        with self._fail_connect(sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sqlite3.OperationalError):
                library_source.connect_source(real)
        self.assertEqual(self.cloud.calls, [])


class TestSnapshotRefreshGate(unittest.TestCase):
    """`AiService._refresh_snapshot` must fail on an errored or not-ready status."""

    def _service(self, status=None, raises: Exception | None = None):
        calls: list = []

        def refresh(*, force: bool):
            calls.append(force)
            if raises is not None:
                raise raises
            return status

        service = object.__new__(library_ai.AiService)  # skip __init__: no threads, no db, no config
        service.store = SimpleNamespace(refresh=refresh)
        return service, calls

    def _gate(self, service) -> bool:
        with mock.patch.object(library_ai, "logger"):
            return service._refresh_snapshot()

    def test_ready_status_is_success(self) -> None:
        service, calls = self._service(LibraryStatus(True, 1, 1, 2, 1))
        self.assertIs(self._gate(service), True)
        self.assertEqual(calls, [True], "must force a refresh after an AI write")

    def test_failed_status_is_failure(self) -> None:
        for label, status, raises in (
            ("error set", LibraryStatus(True, 1, 1, 2, 1, error="disk I/O error"), None),
            ("not db_ready", LibraryStatus(False, None, None, 0, 0), None),
            ("refresh raised", None, RuntimeError("boom")),
        ):
            with self.subTest(case=label):
                service, _ = self._service(status, raises)
                self.assertIs(self._gate(service), False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
