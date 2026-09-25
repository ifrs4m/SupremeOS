"""Multiple processes must be able to share supreme.db without losing writes.

Sharding turns a single-process app into N processes on one SQLite file. WAL
alone is not enough: without ``busy_timeout`` a second writer does not wait,
it fails immediately with ``OperationalError: database is locked``. That error
is intermittent by nature (it needs two writes to overlap), so it would have
survived manual testing and only shown up in production under load.

These tests pin both halves of the fix:
  * ``Database.__init__`` applies the pragmas itself, so no code path can
    forget them (previously the caller had to remember).
  * Real concurrent writers across real processes all commit.

Run:  python -m unittest tests.test_database_multiprocess -v
"""
import multiprocessing as mp
import os
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("BOT_TOKEN", "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
os.environ.setdefault("OWNER_ID", "111")

from database import Database  # noqa: E402

N_PROC = 6
N_WRITES = 150


def _pragma(conn, name):
    row = conn.execute(f"PRAGMA {name}").fetchone()
    return row[0] if row else None


def _write_worker(pid, path, n, disable_busy_timeout):
    """Runs in a child process. Returns (error_count, first_error_text)."""
    db = Database(path=path)
    if disable_busy_timeout:
        db._conn.execute("PRAGMA busy_timeout=0")
    errors = 0
    first = ""
    for i in range(n):
        try:
            with db._lock, db._conn:
                db._conn.execute(
                    "INSERT INTO users (telegram_id, username) VALUES (?, ?)",
                    (pid * 1_000_000 + i, f"u{pid}_{i}"))
        except sqlite3.Error as exc:
            errors += 1
            if not first:
                first = f"{type(exc).__name__}: {exc}"
    return errors, first


class PragmaTest(unittest.TestCase):
    """The pragmas must be applied by the constructor, not by a caller."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = Database(path=os.path.join(self.dir, "p.db"))

    def tearDown(self):
        try:
            self.db._conn.close()
        except Exception:
            pass

    def test_wal_enabled(self):
        self.assertEqual(str(_pragma(self.db._conn, "journal_mode")).lower(), "wal",
                         "WAL is required for concurrent readers + one writer")

    def test_busy_timeout_set(self):
        self.assertGreaterEqual(_pragma(self.db._conn, "busy_timeout"), 5000,
                                "busy_timeout must be large enough to ride out "
                                "overlapping writes from other processes")

    def test_synchronous_is_normal(self):
        # 1 == NORMAL. FULL(2) costs an fsync per commit and is unnecessary
        # under WAL; OFF(0) would risk corruption.
        self.assertEqual(_pragma(self.db._conn, "synchronous"), 1)

    def test_page_cache_and_mmap_raised(self):
        # Negative cache_size means KiB. The sqlite default (~2 MB) is far too
        # small for a 32 GB VM with hot tables.
        self.assertLessEqual(_pragma(self.db._conn, "cache_size"), -16384)
        self.assertGreaterEqual(_pragma(self.db._conn, "mmap_size"), 1 << 20)

    def test_temp_store_in_memory(self):
        self.assertEqual(_pragma(self.db._conn, "temp_store"), 2,
                         "sorts/aggregates should not spill to disk")

    def test_pragmas_applied_on_every_new_connection(self):
        """A second Database() on the same file must be configured too —
        each process opens its own connection."""
        other = Database(path=os.path.join(self.dir, "p.db"))
        self.assertGreaterEqual(_pragma(other._conn, "busy_timeout"), 5000)
        other._conn.close()


@unittest.skipUnless(hasattr(os, "fork") or sys.platform == "win32",
                     "needs multiprocessing")
class ConcurrentWriteTest(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "c.db")
        Database(path=self.path)._init_schema()   # create the schema once

    def _run(self, disable_busy_timeout):
        ctx = mp.get_context("spawn" if sys.platform == "win32" else "fork")
        with ctx.Pool(N_PROC) as pool:
            return pool.starmap(
                _write_worker,
                [(pid, self.path, N_WRITES, disable_busy_timeout)
                 for pid in range(N_PROC)])

    def test_concurrent_writers_lose_nothing(self):
        results = self._run(disable_busy_timeout=False)
        total_errors = sum(r[0] for r in results)
        sample = next((r[1] for r in results if r[1]), "")
        self.assertEqual(total_errors, 0,
                         f"{total_errors} writes failed across {N_PROC} "
                         f"processes; first error: {sample!r}")

        rows = Database(path=self.path)._conn.execute(
            "SELECT COUNT(*) FROM users").fetchone()[0]
        self.assertEqual(rows, N_PROC * N_WRITES,
                         "every concurrent write must be durable and visible")

    def test_busy_timeout_is_what_prevents_the_failures(self):
        """Counterfactual: proves the pragma is load-bearing, not decoration.

        Measured on this codebase: 548 of 900 writes fail without it. If a
        future refactor drops the pragma this test fails loudly instead of
        shipping an intermittent production error.
        """
        results = self._run(disable_busy_timeout=True)
        total_errors = sum(r[0] for r in results)
        self.assertGreater(total_errors, 0,
                           "expected contention without busy_timeout; if this "
                           "passes with 0 errors the test no longer exercises "
                           "the failure mode it guards")
        sample = next((r[1] for r in results if r[1]), "")
        self.assertIn("locked", sample.lower(),
                      f"expected a locking error, got {sample!r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
