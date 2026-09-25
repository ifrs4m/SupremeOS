"""SUPREME shard IPC — length-prefixed JSON-RPC over loopback TCP.

Why this exists
---------------
The platform used to run the management bot + every hosted bot + every
userbot account inside ONE process on ONE asyncio event loop. Python's GIL
means that is ~1 core no matter how many vCPUs the VM has, and any
CPU-heavy work (MTProto AES, ffmpeg glue, JSON parsing of large updates)
blocks *every* bot's reply while it runs.

Sharding splits the fleet across several OS processes, each with its own
event loop and therefore its own core. Those processes still need to talk:
the management bot (lead) must be able to start/stop/clone bots that live
in a different process. That is this module.

Protocol
--------
    frame := uint32_be(length) || utf8_json(length bytes)

    request  {"v":1,"id":int,"op":str,"args":[...],"kwargs":{...}}
    response {"v":1,"id":int,"ok":bool,"result":any | "error":str,"etype":str}

One persistent connection per (client, server) pair. Requests are
multiplexed: many coroutines may await different ids concurrently over the
same socket, and a single reader task routes responses back by id.

Design constraints honoured here
--------------------------------
* No third-party deps beyond the stdlib (this must import before anything
  else, including in the supervisor, which may be running while telegram
  libraries are being upgraded).
* Cross-platform: loopback TCP works identically on Windows and Linux, so
  the same supervisor code runs on the developer's Windows box and on the
  Azure VM. No unix sockets, no fd passing, no named pipes.
* Fail-open: if a shard is unreachable the proxy raises ShardUnavailable,
  which callers translate into a user-facing "that bot is offline" rather
  than crashing the lead process.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import struct
import time
from typing import Any, Awaitable, Callable, Dict, Optional

PROTOCOL_VERSION = 1
_HEADER = struct.Struct(">I")
MAX_FRAME = 64 * 1024 * 1024      # 64 MB — generous for status snapshots

# Per-call ceiling. Control-plane ops are tiny; the only slow ones are
# clone_bot (does a real getMe round trip) and start_all. Those get an
# explicit longer timeout from the caller.
DEFAULT_TIMEOUT = 20.0

# Host the IPC sockets bind to. Loopback only — these sockets carry
# bot tokens and must never be reachable from outside the VM.
IPC_HOST = os.getenv("SUPREME_IPC_HOST", "127.0.0.1")


class ShardError(Exception):
    """Base class for IPC failures."""


class ShardUnavailable(ShardError):
    """The shard process is not reachable (down, restarting, or never came up)."""


# ---------------------------------------------------------------------- #
# serialisation helpers
# ---------------------------------------------------------------------- #
def sanitize(obj: Any, _depth: int = 0) -> Any:
    """Coerce an arbitrary return value into something JSON can carry.

    Shard ops return plain data (lists of dicts, ints, strings, bools) in
    almost every case. The exceptions are the ones that would otherwise
    raise TypeError deep inside the writer task and kill the connection:

    * ``set``/``frozenset`` -> sorted list (sudo id sets, tag sets)
    * ``tuple``             -> list
    * ``bytes``             -> dropped (never ship tokens/session bytes over IPC)
    * live objects (Bot, TelegramClient, Application) -> a descriptor dict, so
      callers can still see *which* object it was without holding a reference
    * anything else         -> str(obj)

    Depth-capped so a self-referential structure cannot blow the stack.
    """
    if _depth > 8:
        return "…"
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, bytes):
        return None
    if isinstance(obj, (set, frozenset)):
        try:
            return [sanitize(v, _depth + 1) for v in sorted(obj, key=repr)]
        except TypeError:
            return [sanitize(v, _depth + 1) for v in obj]
    if isinstance(obj, tuple):
        return [sanitize(v, _depth + 1) for v in obj]
    if isinstance(obj, list):
        return [sanitize(v, _depth + 1) for v in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            out[str(k)] = sanitize(v, _depth + 1)
        return out
    # Live, non-picklable objects. Give the caller something identifiable.
    for attr in ("bot_id", "id", "owner_id"):
        if hasattr(obj, attr):
            try:
                return {"__live__": type(obj).__name__, attr: sanitize(getattr(obj, attr))}
            except Exception:
                pass
    return str(obj)


#: Scalar attributes worth carrying across the wire with an exception, so the
#: caller can react to the *specific* failure instead of a generic error.
#: ``bot_creator._safe_send`` catches ``telethon.errors.FloodWaitError`` and
#: reads ``.seconds``; PTB handlers read ``RetryAfter.retry_after`` and
#: ``TelegramError.message``. Without these the shard's flood waits would
#: arrive as opaque strings and those code paths would silently misbehave.
_EXCEPTION_ATTRS = ("seconds", "retry_after", "status_code", "message",
                    "code", "user_id", "chat_id", "limit")


def _exception_attrs(exc: BaseException) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for name in _EXCEPTION_ATTRS:
        try:
            val = getattr(exc, name, None)
        except Exception:
            continue
        if val is None or isinstance(val, (bool, int, float, str)):
            out[name] = val
    return out


class ShardOpError(ShardError):
    """The shard raised while handling the op.

    Carries the remote exception's type name and its scalar attributes.
    :meth:`raise_local` re-raises the *real* class when the caller supplied
    a registry, so ``except FloodWaitError`` keeps working across a process
    boundary instead of degrading to a generic IPC error.
    """

    def __init__(self, etype: str, message: str, attrs: Optional[dict] = None):
        self.etype = etype
        self.message = message
        self.attrs = dict(attrs or {})
        super().__init__(f"{etype}: {message}")

    def raise_local(self, registry: Optional[Dict[str, type]] = None) -> None:
        """Re-raise as the original exception class if it is known locally."""
        cls = (registry or {}).get(self.etype)
        if cls is not None:
            try:
                # Most telegram exception classes accept a message positionally
                # and expose the rest as plain attributes.
                inst = cls(self.message)
            except Exception:
                try:
                    inst = cls()
                except Exception:
                    inst = None
            if inst is not None:
                for k, v in self.attrs.items():
                    try:
                        setattr(inst, k, v)
                    except Exception:
                        pass
                raise inst
        raise self


async def _read_frame(reader: asyncio.StreamReader) -> Optional[dict]:
    """Read one length-prefixed JSON frame. None on clean EOF."""
    header = await reader.readexactly(_HEADER.size)
    (length,) = _HEADER.unpack(header)
    if length > MAX_FRAME:
        raise ShardError(f"frame too large: {length} bytes")
    payload = await reader.readexactly(length)
    return json.loads(payload.decode("utf-8"))


def _write_frame(writer: asyncio.StreamWriter, obj: dict) -> None:
    payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    writer.write(_HEADER.pack(len(payload)) + payload)


# ---------------------------------------------------------------------- #
# server
# ---------------------------------------------------------------------- #
class ShardServer:
    """Async JSON-RPC server exposing a role's control-plane ops.

    Register ops with :meth:`op`. A handler may be sync or async; sync
    handlers are executed directly on the loop (they are expected to be
    cheap dict lookups — anything blocking belongs behind ``to_thread``
    in the role code, not here).
    """

    def __init__(self, name: str, host: str = IPC_HOST, port: int = 0):
        self.name = name
        self.host = host
        self.requested_port = port
        self.port: Optional[int] = None
        self._ops: Dict[str, Callable[..., Any]] = {}
        self._server: Optional[asyncio.AbstractServer] = None
        self._writers: set = set()
        self._conns = 0
        self._started_at = time.monotonic()
        self.calls_served = 0
        self.last_error: Optional[str] = None
        # Built-ins every shard answers, so the supervisor can health-check
        # a process uniformly regardless of role.
        self.op("_ping")(self._ping)
        self.op("_stats")(self._stats)

    # -- registration -------------------------------------------------- #
    def op(self, name: str):
        def deco(fn):
            if name in self._ops and not getattr(fn, "_override", False):
                raise ValueError(f"op {name!r} already registered on {self.name}")
            self._ops[name] = fn
            return fn
        return deco

    def register_object(self, obj: Any, names: Optional[list] = None) -> None:
        """Expose every public method of ``obj`` as an op.

        Lets a role do ``server.register_object(host_manager)`` and get the
        whole BotHostManager surface for free, instead of hand-writing 15
        wrappers that drift out of sync with the real class.
        """
        for attr in names or dir(obj):
            if attr.startswith("_"):
                continue
            fn = getattr(obj, attr, None)
            if fn is None or not callable(fn):
                continue
            if attr in self._ops:
                continue
            self._ops[attr] = fn

    # -- lifecycle ----------------------------------------------------- #
    async def start(self) -> int:
        """Bind and serve. Returns the port actually bound.

        ``port=0`` asks the OS for a free port, which is the normal case —
        the worker publishes the resolved port to the registry so the lead
        can find it. A fixed port is retried upward on EADDRINUSE so a
        stale TIME_WAIT from the previous run does not wedge startup.
        """
        if self._server is not None:
            return self.port
        candidates = ([self.requested_port] if self.requested_port
                      else [0]) + [self.requested_port + i for i in range(1, 40)]
        last_exc: Optional[Exception] = None
        for port in candidates:
            try:
                self._server = await asyncio.start_server(
                    self._handle_conn, host=self.host, port=port,
                    backlog=128, limit=MAX_FRAME)
                break
            except OSError as e:
                last_exc = e
                self._server = None
                continue
        if self._server is None:
            raise ShardError(f"could not bind {self.host}: {last_exc}")
        sock = self._server.sockets[0]
        self.port = sock.getsockname()[1]
        return self.port

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        async with self._server:
            await self._server.serve_forever()

    async def stop(self) -> None:
        """Stop accepting and close every live connection.

        ``asyncio.Server.close()`` only stops the listening socket — accepted
        connections keep working. For a shard that is shutting down that is
        wrong: the lead would keep using a socket whose owning process is
        about to exit, and its next call would fail in a confusing place
        instead of immediately reporting the shard as unavailable. Closing
        the writers here makes the lead's reader task see EOF right away.
        """
        if self._server is None:
            return
        self._server.close()
        for writer in list(self._writers):
            try:
                writer.close()
            except Exception:
                pass
        self._writers.clear()
        try:
            await self._server.wait_closed()
        except Exception:
            pass
        self._server = None

    # -- request handling ---------------------------------------------- #
    async def _handle_conn(self, reader: asyncio.StreamReader,
                           writer: asyncio.StreamWriter) -> None:
        """Serve one connection.

        Requests are dispatched in *their own tasks*, not awaited inline.
        Awaiting inline would serialise the connection: one slow op (say
        ``clone_bot``, which does a real getMe round trip) would block
        every other caller sharing that socket, which is exactly the
        head-of-line blocking this whole sharding exercise exists to
        remove. Responses may therefore arrive out of order — the client
        routes them by request id, so that is fine.
        """
        self._conns += 1
        self._writers.add(writer)
        write_lock = asyncio.Lock()
        inflight: set = set()

        async def _serve(req: dict) -> None:
            resp = await self._dispatch(req)
            try:
                async with write_lock:
                    _write_frame(writer, resp)
                    await writer.drain()
            except (ConnectionResetError, BrokenPipeError, OSError):
                pass

        try:
            while True:
                try:
                    req = await _read_frame(reader)
                except (asyncio.IncompleteReadError, ConnectionResetError):
                    break
                except ShardError:
                    break
                if req is None:
                    break
                task = asyncio.create_task(_serve(req))
                inflight.add(task)
                task.add_done_callback(inflight.discard)
        except asyncio.CancelledError:
            raise
        except Exception as e:                       # pragma: no cover
            self.last_error = f"{type(e).__name__}: {e}"
        finally:
            # Let already-dispatched ops finish and flush their replies
            # before the socket goes away, otherwise the client sees a
            # truncated connection and reports the shard as down.
            if inflight:
                await asyncio.gather(*list(inflight), return_exceptions=True)
            self._conns -= 1
            self._writers.discard(writer)
            try:
                writer.close()
            except Exception:
                pass

    async def _dispatch(self, req: dict) -> dict:
        rid = req.get("id")
        op = req.get("op")
        handler = self._ops.get(op)
        if handler is None:
            return {"v": PROTOCOL_VERSION, "id": rid, "ok": False,
                    "etype": "UnknownOp", "error": f"no op {op!r} on shard {self.name}"}
        try:
            result = handler(*(req.get("args") or []), **(req.get("kwargs") or {}))
            if inspect.isawaitable(result):
                result = await result
            self.calls_served += 1
            return {"v": PROTOCOL_VERSION, "id": rid, "ok": True,
                    "result": sanitize(result)}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.last_error = f"{op}: {type(e).__name__}: {e}"
            return {"v": PROTOCOL_VERSION, "id": rid, "ok": False,
                    "etype": type(e).__name__, "error": str(e),
                    "eattrs": _exception_attrs(e)}

    # -- built-ins ----------------------------------------------------- #
    def _ping(self) -> dict:
        return {"name": self.name, "pid": os.getpid(),
                "uptime": round(time.monotonic() - self._started_at, 2)}

    def _stats(self) -> dict:
        return {"name": self.name, "pid": os.getpid(),
                "ops": sorted(self._ops), "calls": self.calls_served,
                "conns": self._conns, "last_error": self.last_error,
                "uptime": round(time.monotonic() - self._started_at, 2),
                "mem": _process_rss_mb()}


def _process_rss_mb() -> Optional[float]:
    """Best-effort RSS in MB, stdlib-only."""
    try:
        if os.name == "nt":
            import ctypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                            ("PeakWorkingSetSize", ctypes.c_size_t),
                            ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t)]

            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                return round(pmc.WorkingSetSize / 1048576, 1)
            return None
        with open("/proc/self/statm", encoding="ascii") as f:
            pages = int(f.read().split()[1])
        return round(pages * os.sysconf("SC_PAGE_SIZE") / 1048576, 1)
    except Exception:
        return None


# ---------------------------------------------------------------------- #
# client
# ---------------------------------------------------------------------- #
class ShardClient:
    """Persistent, reconnecting client for one shard.

    Concurrent callers share a single socket; a background reader task
    routes each response to the future registered under its request id.
    Reconnect is lazy (on next call) with bounded backoff, so a shard
    restart does not need any intervention from the lead.
    """

    def __init__(self, name: str, host: str = IPC_HOST, port: int = 0,
                 connect_timeout: float = 5.0,
                 exc_registry: Optional[Dict[str, type]] = None):
        self.name = name
        self.host = host
        self.port = port
        self.connect_timeout = connect_timeout
        # Maps a remote exception's type name -> the local class, so errors
        # like FloodWaitError are re-raised as themselves (see ShardOpError).
        self.exc_registry: Dict[str, type] = dict(exc_registry or {})
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._pending: Dict[int, asyncio.Future] = {}
        self._next_id = 0
        self._write_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._down_since: Optional[float] = None
        self._backoff_until = 0.0
        self.calls = 0
        self.errors = 0

    # -- connection ---------------------------------------------------- #
    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    def set_endpoint(self, host: str, port: int) -> None:
        """Repoint at a new port (shard restarted on a different port)."""
        if (host, port) == (self.host, self.port):
            return
        self.host, self.port = host, port
        self._mark_down()

    async def _ensure_connected(self) -> None:
        if self.connected:
            return
        now = time.monotonic()
        if now < self._backoff_until:
            raise ShardUnavailable(
                f"shard {self.name} backoff for {self._backoff_until - now:.1f}s")
        async with self._connect_lock:
            if self.connected:
                return
            try:
                self._reader, self._writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.port),
                    timeout=self.connect_timeout)
            except (OSError, asyncio.TimeoutError) as e:
                self._fail_connect()
                raise ShardUnavailable(f"shard {self.name} @ {self.host}:{self.port}: "
                                       f"{type(e).__name__}") from e
            self._down_since = None
            self._reader_task = asyncio.create_task(
                self._read_loop(), name=f"ipc-read:{self.name}")
            _KEEPALIVE.add(self._reader_task)
            self._reader_task.add_done_callback(_KEEPALIVE.discard)

    def _fail_connect(self) -> None:
        self.errors += 1
        if self._down_since is None:
            self._down_since = time.monotonic()
        down_for = time.monotonic() - self._down_since
        self._backoff_until = time.monotonic() + min(0.25 * (1 + down_for), 5.0)

    def _mark_down(self) -> None:
        self._close_transport()
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ShardUnavailable(f"shard {self.name} went away"))
        self._pending.clear()

    def _close_transport(self) -> None:
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
        self._reader_task = None
        if self._writer is not None:
            try:
                self._writer.close()
            except Exception:
                pass
        self._reader = self._writer = None

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                try:
                    resp = await _read_frame(self._reader)
                except (asyncio.IncompleteReadError, ConnectionResetError):
                    resp = None
                except ShardError:
                    resp = None
                if resp is None:
                    break
                fut = self._pending.pop(resp.get("id"), None)
                if fut is None or fut.done():
                    continue
                if resp.get("ok"):
                    fut.set_result(resp.get("result"))
                else:
                    fut.set_exception(ShardOpError(
                        resp.get("etype", "ShardError"),
                        resp.get("error", "unknown"),
                        resp.get("eattrs")))
        except asyncio.CancelledError:
            raise
        finally:
            self._mark_down()

    # -- calls --------------------------------------------------------- #
    async def call(self, op: str, *args: Any, timeout: Optional[float] = None,
                   **kwargs: Any) -> Any:
        """Invoke ``op`` on the shard and await its (sanitised) result."""
        deadline = timeout if timeout is not None else DEFAULT_TIMEOUT
        await self._ensure_connected()
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        req = {"v": PROTOCOL_VERSION, "id": rid, "op": op,
               "args": sanitize(list(args)), "kwargs": sanitize(kwargs)}
        try:
            async with self._write_lock:
                _write_frame(self._writer, req)
                await self._writer.drain()
        except Exception as e:
            self._pending.pop(rid, None)
            self._mark_down()
            raise ShardUnavailable(f"shard {self.name} write failed: "
                                   f"{type(e).__name__}") from e
        try:
            self.calls += 1
            return await asyncio.wait_for(fut, timeout=deadline)
        except asyncio.TimeoutError:
            self._pending.pop(rid, None)
            self.errors += 1
            raise ShardUnavailable(f"shard {self.name} op {op!r} timed out "
                                   f"after {deadline}s") from None
        except ShardOpError as e:
            self.errors += 1
            # Re-raise as the original class when we know it locally, so
            # callers' `except FloodWaitError` / `except RetryAfter` blocks
            # behave identically whether the shard is in-process or not.
            e.raise_local(self.exc_registry)
            raise

    async def close(self) -> None:
        self._mark_down()


# asyncio only keeps weak refs to tasks — a reader task with no strong
# reference can be garbage collected mid-flight, silently killing the
# connection. This set holds them until they finish.
_KEEPALIVE: set = set()
