"""Per-process runtime setup shared by every SUPREME shard.

Three things a shard needs before it does any Telegram work:

1. **Non-blocking logging.** ``logging.FileHandler`` writes synchronously on
   whatever thread emitted the record — for a bot that is the event-loop
   thread. A ``QueueHandler``/``QueueListener`` pair moves the actual file
   writes to a dedicated thread, so a slow Azure disk can never stall a
   reply. This matters more once sharded: each process writes its own log.

2. **Multi-process-safe SQLite.** Sharding means several processes open the
   same database file. WAL already permits that (one writer, many readers),
   but the default ``busy_timeout`` is 0 — a second writer gets
   ``database is locked`` immediately instead of waiting. Every connection
   here sets a real busy timeout plus page-cache/mmap pragmas, and the
   in-process ``threading.Lock`` is retained so the manager's own threads
   still serialise.

3. **A cross-platform single-instance lock** (see ``shard.registry.pid_alive``
   for the Windows/POSIX split that the old ``ctypes.windll``-only version
   got wrong).
"""
from __future__ import annotations

import atexit
import logging
import logging.handlers
import os
import queue
import sqlite3
import sys
import threading
from typing import Optional

from config import config

# ---------------------------------------------------------------------- #
# logging
# ---------------------------------------------------------------------- #
_LOG_QUEUE: "queue.Queue[logging.LogRecord]" = queue.Queue(-1)
_LISTENER: Optional[logging.handlers.QueueListener] = None
_CONFIGURED = False


class ShardContextFilter(logging.Filter):
    """Prefix every record with the shard name so one merged log stays readable.

    With several processes writing to the same console it is otherwise
    impossible to tell which shard a line came from.

    ``ctx`` (the ``USER:… CHAT:…`` tag) is delegated to ``logger.py``'s
    existing ``UserContextFilter`` rather than reimplemented here — that
    filter is what turns ``log_user(..., extra={"user_id": …})`` into a
    readable tag, and duplicating it would silently drop user context from
    logs the moment one copy drifted.
    """

    def __init__(self, shard_name: str, user_ctx: Optional[logging.Filter] = None):
        super().__init__()
        self.shard_name = shard_name
        self._user_ctx = user_ctx

    def filter(self, record: logging.LogRecord) -> bool:
        record.shard = self.shard_name
        if self._user_ctx is not None:
            try:
                self._user_ctx.filter(record)
            except Exception:
                pass
        # UserContextFilter uses "-" as its no-context placeholder. That reads
        # fine on its own but glues onto the shard name ("host-0-"), so here it
        # becomes empty and the format string supplies the spacing.
        ctx = getattr(record, "ctx", None)
        record.ctx = "" if (not ctx or ctx == "-") else ctx
        return True


# %(shard)-10s pads the shard column so lines from shards with different name
# lengths ("lead" vs "ub-1") still line up when several processes share one
# console or one merged log file.
_SHARD_FORMAT = ("%(asctime)s [%(levelname)s] %(shard)-10s%(ctx)s "
                 "%(name)s: %(message)s")


def setup_shard_logging(shard_name: str, level: Optional[str] = None,
                        log_dir: Optional[str] = None) -> logging.Logger:
    """Configure root logging for this process. Safe to call once.

    Returns the root logger. Subsequent calls are no-ops (the supervisor
    imports this module in the child, and role code may call it again).
    """
    global _LISTENER, _CONFIGURED
    if _CONFIGURED:
        return logging.getLogger()
    _CONFIGURED = True

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    # Never emit a secondary "--- Logging error ---" traceback from handlers.
    logging.raiseExceptions = False

    root = logging.getLogger()
    root.setLevel(getattr(logging, (level or config.LOG_LEVEL or "INFO").upper(),
                          logging.INFO))

    # logger.SafeFormatter guarantees a default ``ctx`` on records that never
    # passed through UserContextFilter (telethon, PTB, ffmpeg probes). Without
    # it those third-party records raise KeyError inside the handler and emit
    # a secondary "--- Logging error ---" traceback.
    try:
        from logger import SafeFormatter, UserContextFilter
        fmt = SafeFormatter(_SHARD_FORMAT)
        user_ctx: Optional[logging.Filter] = UserContextFilter()
    except Exception:
        fmt = logging.Formatter(_SHARD_FORMAT)
        user_ctx = None
    ctx = ShardContextFilter(shard_name, user_ctx)
    root.addFilter(ctx)

    # Everything the app emits goes into the queue (cheap, non-blocking)...
    root.addHandler(logging.handlers.QueueHandler(_LOG_QUEUE))

    # ...and the listener drains it to the real handlers on its own thread.
    sinks: list = []
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    sinks.append(console)

    directory = log_dir or config.LOG_DIR or "logs"
    try:
        os.makedirs(directory, exist_ok=True)
        safe = "".join(c for c in shard_name if c.isalnum() or c in "-_")
        fh = logging.FileHandler(os.path.join(directory, f"supreme-{safe}.log"),
                                 encoding="utf-8")
        fh.setFormatter(fmt)
        sinks.append(fh)
    except OSError:
        pass

    for sink in sinks:
        sink.addFilter(ctx)

    _LISTENER = logging.handlers.QueueListener(_LOG_QUEUE, *sinks,
                                               respect_handler_level=True)
    _LISTENER.start()
    atexit.register(stop_shard_logging)

    for noisy in ("httpx", "httpcore", "telegram._httputils",
                  "telethon.network.mtprotosender", "telethon.client.updates",
                  "moviepy", "PIL", "urllib3", "asyncio", "hpack", "h2"):
        logging.getLogger(noisy).setLevel(logging.ERROR)

    return root


def stop_shard_logging() -> None:
    """Flush and stop the listener. Call on shutdown so no records are lost."""
    global _LISTENER
    if _LISTENER is not None:
        try:
            _LISTENER.stop()
        except Exception:
            pass
        _LISTENER = None


# ---------------------------------------------------------------------- #
# database
# ---------------------------------------------------------------------- #
# Long enough to ride out a concurrent writer, short enough that a wedged
# lock surfaces as an error instead of hanging the event loop for a minute.
BUSY_TIMEOUT_MS = int(os.getenv("SUPREME_DB_BUSY_TIMEOUT_MS", "8000"))


def apply_multiprocess_pragmas(conn: sqlite3.Connection) -> None:
    """Make a SQLite connection safe and fast when several processes share it.

    ``journal_mode=WAL``  — readers never block the writer (already set by
                            ``Database.__init__``; idempotent here so this
                            helper also works on connections it did not open).
    ``busy_timeout``     — wait instead of failing with "database is locked".
                            Without this, sharded mode throws on the first
                            concurrent write from two processes.
    ``synchronous=NORMAL``— durability is still crash-safe under WAL, but we
                            skip an fsync per commit.
    ``cache_size``/``mmap``— the VM has 32 GB; the old default (~2 MB page
                            cache) re-read hot rows from disk constantly.
    ``temp_store=MEMORY`` — keep sort/aggregate spill off the disk.
    """
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    for pragma in (
        f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}",
        "PRAGMA synchronous=NORMAL",
        "PRAGMA cache_size=-65536",          # 64 MB page cache
        "PRAGMA temp_store=MEMORY",
        "PRAGMA mmap_size=268435456",         # 256 MB mmap
    ):
        try:
            conn.execute(pragma)
        except sqlite3.Error:
            pass


def open_shard_db():
    """Open this process's own ``Database`` connection.

    Each shard needs its *own* connection object — ``sqlite3`` connections
    are not fork-safe and must not be shared across processes. ``Database``
    already uses ``check_same_thread=False`` plus a ``threading.Lock``, which
    is correct for one process with several threads.
    """
    from database import Database
    db = Database()
    apply_multiprocess_pragmas(db._conn)
    return db


# ---------------------------------------------------------------------- #
# single-instance lock
# ---------------------------------------------------------------------- #
class InstanceLock:
    """Per-shard PID-file lock.

    The old implementation used one global ``supreme.pid``, which is wrong
    once sharded: shard 1 would see shard 0's lock and refuse to start.
    Locks are therefore named per shard.

    ``pid_alive`` is cross-platform (see shard.registry) — the previous
    ``ctypes.windll``-only probe raised ``AttributeError`` on Linux, so any
    unclean shutdown left the platform unable to restart.
    """

    def __init__(self, name: str, directory: str = "state"):
        safe = "".join(c for c in name if c.isalnum() or c in "-_")
        self.path = os.path.join(directory, f"{safe}.pid")
        self._acquired = False

    def acquire(self) -> bool:
        from shard.registry import pid_alive
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        for _ in range(2):
            try:
                # O_CREAT|O_EXCL is atomic: two processes starting at the
                # same instant cannot both pass.
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(str(os.getpid()))
                self._acquired = True
                return True
            except FileExistsError:
                old = self._read_pid()
                if old is not None and old != os.getpid() and pid_alive(old):
                    print(f"[SUPREME] {self.path} held by live PID {old} — "
                          f"stop that process first.")
                    return False
                # Stale lock from a crash — clear and retry once.
                try:
                    os.remove(self.path)
                except OSError:
                    pass
                continue
            except OSError:
                return True          # cannot lock; run anyway rather than die
        return False

    def _read_pid(self) -> Optional[int]:
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = f.read().strip()
        except OSError:
            return None
        return int(raw) if raw.lstrip("-").isdigit() else None

    def release(self) -> None:
        if not self._acquired:
            return
        try:
            if self._read_pid() == os.getpid():
                os.remove(self.path)
        except OSError:
            pass
        self._acquired = False

    def __enter__(self):
        if not self.acquire():
            raise RuntimeError(f"another instance holds {self.path}")
        return self

    def __exit__(self, *exc):
        self.release()
        return False


# ---------------------------------------------------------------------- #
# event loop
# ---------------------------------------------------------------------- #
def install_event_loop_policy() -> str:
    """Use uvloop when available (Linux). Returns what was installed.

    uvloop replaces the selector loop with libuv — typically 2-4x faster
    socket churn, which is most of what a polling bot does. It is optional
    and has no Windows wheel, so absence is not an error.
    """
    try:
        import uvloop
        uvloop.install()
        return "uvloop"
    except ImportError:
        pass
    except Exception:
        pass
    if sys.platform == "win32":
        # ProactorEventLoop (the 3.8+ Windows default) is required for
        # subprocess support; SelectorEventLoop would break ffmpeg spawning.
        try:
            asyncio_policy = __import__("asyncio").WindowsProactorEventLoopPolicy
            __import__("asyncio").set_event_loop_policy(asyncio_policy())
            return "proactor"
        except Exception:
            return "default"
    return "default"


def anchor_paths() -> None:
    """Pin relative paths (sessions/, data/, .env, state/) to the project root.

    Every module in this codebase uses relative paths, so a worker launched
    with a different cwd would silently create a second ``state/`` tree and
    lose its sessions. Called at the top of each worker entrypoint.

    ``runtime.py`` sits directly in the project root (next to ``config.py``
    and ``supreme.py``), so the root is this file's own directory.
    """
    root = os.path.dirname(os.path.abspath(__file__))
    if os.path.isdir(root):
        os.chdir(root)
    if root not in sys.path:
        sys.path.insert(0, root)
