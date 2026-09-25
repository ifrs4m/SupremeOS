"""``RemoteBotHost`` — a ``BotHostManager`` that actually lives elsewhere.

The management bot (lead process) talks to hosted bots through this class.
It exposes **exactly the same surface** as ``bot_hosting.BotHostManager`` —
same method names, same sync/async split, same return shapes — so
``management_bot.py`` needs no changes to run sharded. That is deliberate:
the management bot calls ``self.host.*`` in ~50 places, and rewriting those
would be both risky and pointless.

The hard part: several of those calls are **synchronous**
(``find_bot``, ``tenant_bot_list``, ``owner_for_token``, ``tenant_ids``)
and are invoked from synchronous text builders like ``_status_text`` and
``_health_text``. You cannot ``await`` inside them, and you cannot do an
IPC round trip without awaiting.

Solution — snapshot cache
-------------------------
Each shard publishes a ``snapshot()`` of its fleet state. A background task
here refreshes those snapshots every ``SNAPSHOT_INTERVAL`` seconds and
merges them into one fleet-wide cache. Synchronous accessors read the
cache (never block, never raise); asynchronous mutators perform a real IPC
call and then force an immediate refresh so the next status render is
current.

Status displays tolerate ~1s staleness. Mutations do not, and they don't
use the cache.

Live objects
------------
``find_bot`` historically returns ``(token, app)`` where ``app`` is a PTB
``Application``. Applications cannot cross a process boundary, and every
use of the returned object in ``management_bot.py`` is read-only metadata
(``app.bot.id``, ``app.bot.username``, ``app.updater.running``). So the
proxy returns ``(token, RemoteApp)`` — a stub carrying exactly those
fields, snapshotted from the owning shard.

Security note
-------------
Snapshots contain bot tokens (the mybots dashboard legitimately needs them
to show a user their own token). They travel over **loopback TCP only**;
``shard.ipc`` binds ``127.0.0.1`` and ``ipc.sanitize`` strips ``bytes``
so session material can never ride along by accident.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Tuple

from bot_hosting import duplicate_host_message
from config import config
from shard.ipc import ShardClient, ShardError, ShardUnavailable
from shard.topology import ShardPlan

logger = logging.getLogger("supreme.remote.host")

# How often the fleet cache is refreshed. 1s keeps dashboards honest
# without generating meaningful IPC traffic (one small JSON doc per shard).
SNAPSHOT_INTERVAL = float(__import__("os").getenv("SUPREME_SNAPSHOT_INTERVAL", "1.0"))

# clone_bot does a real getMe round trip to Telegram before answering.
CLONE_TIMEOUT = 45.0
# start_all brings up every bot in a shard with a staggered connect.
STARTALL_TIMEOUT = 180.0
LATENCY_TIMEOUT = 15.0


# ---------------------------------------------------------------------- #
# read-only stand-ins for PTB objects that live in another process
# ---------------------------------------------------------------------- #
class _RemoteUpdater:
    __slots__ = ("running",)

    def __init__(self, running: bool):
        self.running = running


class _RemoteBot:
    __slots__ = ("id", "username", "token", "first_name")

    def __init__(self, bot_id, username, token, first_name=""):
        self.id = bot_id
        self.username = username
        self.token = token
        self.first_name = first_name


class RemoteApp:
    """Duck-types the handful of ``Application`` attributes callers read."""
    __slots__ = ("bot", "updater", "shard_index")

    def __init__(self, bot: _RemoteBot, running: bool, shard_index: int):
        self.bot = bot
        self.updater = _RemoteUpdater(running)
        self.shard_index = shard_index


# ---------------------------------------------------------------------- #
# the proxy
# ---------------------------------------------------------------------- #
class RemoteBotHost:
    def __init__(self, plan: ShardPlan, clients: Dict[int, ShardClient]):
        self.plan = plan
        self._clients = dict(clients)          # shard_index -> ShardClient
        self._task: Optional[asyncio.Task] = None

        # ---- merged fleet cache (written only by _refresh) ----
        self._tokens: List[str] = []
        self._owners: Dict[str, int] = {}
        self._running: bool = False
        self._tenant_ids: List[int] = []
        self._bots_by_owner: Dict[int, List[dict]] = {}
        self._status_lines: List[str] = []
        self._task_summary: Dict[int, list] = {}
        # ref (lowercased id / username / token / token-prefix) -> entry
        self._by_ref: Dict[str, dict] = {}
        self._shard_names: Dict[int, str] = {}
        self._shard_alive: Dict[int, bool] = {}
        self._last_refresh = 0.0
        self.refresh_count = 0

    # -- lifecycle ----------------------------------------------------- #
    @property
    def shard_count(self) -> int:
        return self.plan.shard_count

    def set_clients(self, clients: Dict[int, ShardClient]) -> None:
        """Re-point at shards discovered after construction."""
        self._clients = dict(clients)

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._refresh_loop(),
                                         name="remote-host-refresh")
        _KEEPALIVE.add(self._task)
        self._task.add_done_callback(_KEEPALIVE.discard)
        await self._refresh()          # prime the cache before first use

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None

    async def _refresh_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(SNAPSHOT_INTERVAL)
                await self._refresh()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug("host cache refresh failed: %s", e)

    async def _refresh(self) -> None:
        """Pull every shard's snapshot and merge into one fleet view."""
        if not self._clients:
            return
        results = await asyncio.gather(
            *[self._call(i, "snapshot", timeout=10.0) for i in sorted(self._clients)],
            return_exceptions=True)

        tokens: List[str] = []
        owners: Dict[str, int] = {}
        tenant_ids: set = set()
        bots_by_owner: Dict[int, List[dict]] = {}
        status_lines: List[str] = []
        task_summary: Dict[int, list] = {}
        by_ref: Dict[str, dict] = {}
        shard_names: Dict[int, str] = {}
        alive: Dict[int, bool] = {}
        any_running = False

        for idx, res in zip(sorted(self._clients), results):
            if isinstance(res, BaseException) or not isinstance(res, dict):
                alive[idx] = False
                status_lines.append(f"⚠️ shard {idx}: offline "
                                    f"({type(res).__name__ if isinstance(res, BaseException) else 'no data'})")
                continue
            alive[idx] = True
            shard_names[idx] = res.get("name") or f"host-{idx}"
            any_running = any_running or bool(res.get("running"))
            for t in res.get("tokens") or []:
                if t not in tokens:
                    tokens.append(t)
            for t, o in (res.get("owners") or {}).items():
                try:
                    owners[t] = int(o)
                except (TypeError, ValueError):
                    continue
            for o in res.get("tenant_ids") or []:
                try:
                    tenant_ids.add(int(o))
                except (TypeError, ValueError):
                    continue
            for o_str, bots in (res.get("tenant_bot_list") or {}).items():
                try:
                    oid = int(o_str)
                except (TypeError, ValueError):
                    continue
                bots_by_owner.setdefault(oid, []).extend(bots or [])
            for o_str, rows in (res.get("task_summary") or {}).items():
                try:
                    oid = int(o_str)
                except (TypeError, ValueError):
                    continue
                task_summary.setdefault(oid, []).extend(rows or [])
            status_lines.extend(res.get("status_lines") or [])

            for entry in res.get("bot_index") or []:
                if not isinstance(entry, dict):
                    continue
                entry["shard_index"] = idx
                for key in entry.get("refs") or []:
                    if isinstance(key, str) and key:
                        by_ref[key.lower()] = entry

        # Publish atomically: readers are synchronous and must never see a
        # half-updated cache (e.g. a token present in _by_ref but missing
        # from _owners, which would mis-attribute ownership in a guard).
        self._tokens = tokens
        self._owners = owners
        self._running = any_running
        self._tenant_ids = sorted(tenant_ids)
        self._bots_by_owner = bots_by_owner
        self._status_lines = status_lines
        self._task_summary = task_summary
        self._by_ref = by_ref
        self._shard_names = shard_names
        self._shard_alive = alive
        import time as _t
        self._last_refresh = _t.monotonic()
        self.refresh_count += 1

    # -- plumbing ------------------------------------------------------ #
    async def _call(self, shard_index: int, op: str, *args: Any,
                    timeout: Optional[float] = None, **kwargs: Any) -> Any:
        client = self._clients.get(shard_index)
        if client is None:
            raise ShardUnavailable(f"no host shard {shard_index}")
        return await client.call(op, *args, timeout=timeout, **kwargs)

    async def _broadcast(self, op: str, *args: Any, timeout: Optional[float] = None,
                         **kwargs: Any) -> List[Any]:
        """Run ``op`` on every shard. Returns per-shard results (exceptions kept)."""
        if not self._clients:
            return []
        return list(await asyncio.gather(
            *[self._call(i, op, *args, timeout=timeout, **kwargs)
              for i in sorted(self._clients)],
            return_exceptions=True))

    def _shard_for_ref(self, ref: str) -> Optional[int]:
        entry = self._by_ref.get(str(ref or "").strip().lstrip("@").lower())
        return entry.get("shard_index") if entry else None

    async def _call_for_ref(self, ref: str, op: str, *args: Any,
                            timeout: Optional[float] = None, **kwargs: Any):
        """Route a by-reference op to the owning shard.

        Falls back to broadcasting when the cache has no entry for the ref —
        that happens for a bot cloned moments ago (cache not yet refreshed)
        or when the shard that owns it was down during the last refresh.
        Broadcasting is correct, just slower: every other shard answers
        "no hosted bot matches".
        """
        idx = self._shard_for_ref(ref)
        if idx is not None and idx in self._clients:
            try:
                return await self._call(idx, op, *args, timeout=timeout, **kwargs)
            except ShardUnavailable:
                pass
        results = await self._broadcast(op, *args, timeout=timeout, **kwargs)
        for res in results:
            if isinstance(res, BaseException):
                continue
            # Conventions differ per op; return the first "hit".
            if op == "find_bot" and res:
                return res
            if op == "bot_latency_ms" and res is not None:
                return res
            if op in ("unhost_bot", "stop_bot", "start_bot", "restart_bot"):
                if isinstance(res, (list, tuple)) and len(res) >= 1 and res[0]:
                    return res
                if res not in (None, False, [], {}):
                    return res
        # Nothing matched — surface the first real error if there was one,
        # otherwise a clean "not found" so callers show their normal message.
        for res in results:
            if isinstance(res, ShardError):
                raise res
        if op == "find_bot":
            return None
        if op == "bot_latency_ms":
            return None
        return (False, f"no hosted bot matches `{ref}`")

    # ------------------------------------------------------------------ #
    # BotHostManager-compatible surface
    # ------------------------------------------------------------------ #
    # -- attributes ---------------------------------------------------- #
    @property
    def tokens(self) -> List[str]:
        return list(self._tokens)

    @property
    def owners(self) -> Dict[str, int]:
        return dict(self._owners)

    @property
    def running(self) -> bool:
        return self._running

    @property
    def apps(self) -> List[RemoteApp]:
        """Remote stand-ins, one per hosted bot (callers only read metadata)."""
        out = []
        seen = set()
        for entry in self._by_ref.values():
            token = entry.get("token")
            if not token or token in seen:
                continue
            seen.add(token)
            out.append(RemoteApp(
                _RemoteBot(entry.get("bot_id"), entry.get("username"), token),
                bool(entry.get("running")), entry.get("shard_index", 0)))
        return out

    # -- sync lookups (cache-backed) ----------------------------------- #
    def owner_for_token(self, token) -> int:
        try:
            return int(self._owners.get(str(token), config.OWNER_ID))
        except (TypeError, ValueError):
            return config.OWNER_ID

    def tenant_ids(self) -> List[int]:
        return list(self._tenant_ids)

    def tenant_bot_count(self, owner_id) -> int:
        try:
            return len(self._bots_by_owner.get(int(owner_id), []))
        except (TypeError, ValueError):
            return 0

    @property
    def tenant_count(self) -> int:
        return len(self._tenant_ids)

    def tenant_bot_list(self, owner_id) -> List[dict]:
        try:
            bots = list(self._bots_by_owner.get(int(owner_id), []))
        except (TypeError, ValueError):
            return []
        bots.sort(key=lambda b: (b.get("username") or "") or str(b.get("id") or ""))
        return bots

    def tenant_task_summary(self, owner_id) -> List[tuple]:
        """Hosted task groups for one tenant — replaces the direct
        ``hosted_bots.core.tenant_task_summary`` read the management bot
        used to do (that dict is empty in the lead process under sharding).
        """
        try:
            rows = self._task_summary.get(int(owner_id), [])
        except (TypeError, ValueError):
            return []
        out = []
        for row in rows:
            if isinstance(row, (list, tuple)) and len(row) >= 3:
                out.append((row[0], row[1], row[2]))
        return out

    def status_lines(self) -> List[str]:
        return list(self._status_lines)

    def find_bot(self, bot_ref) -> Optional[Tuple[str, RemoteApp]]:
        ref = str(bot_ref or "").strip().lstrip("@").lower()
        if not ref:
            return None
        entry = self._by_ref.get(ref)
        if not entry:
            return None
        token = entry.get("token")
        if not token:
            return None
        return token, RemoteApp(
            _RemoteBot(entry.get("bot_id"), entry.get("username"), token),
            bool(entry.get("running")), entry.get("shard_index", 0))

    def shard_for_owner(self, owner_id) -> int:
        return self.plan.shard_for(owner_id)

    def fleet_health(self) -> dict:
        """Per-shard liveness — surfaced by the platform health command."""
        return {"shards": {str(i): bool(a) for i, a in sorted(self._shard_alive.items())},
                "names": {str(i): n for i, n in sorted(self._shard_names.items())},
                "bots": len(self._tokens), "running": self._running,
                "refreshes": self.refresh_count,
                "age": round(__import__("time").monotonic() - self._last_refresh, 2)
                if self._last_refresh else None}

    # -- async control plane ------------------------------------------- #
    async def load_tokens(self) -> List[str]:
        await self._broadcast("load_tokens", timeout=30.0)
        await self._refresh()
        return self.tokens

    async def start_all(self) -> None:
        await self._broadcast("start_all", timeout=STARTALL_TIMEOUT)
        await self._refresh()

    async def stop_all(self) -> None:
        await self._broadcast("stop_all", timeout=STARTALL_TIMEOUT)
        await self._refresh()

    async def bot_latency_ms(self, bot_ref) -> Optional[float]:
        try:
            res = await self._call_for_ref(bot_ref, "bot_latency_ms", bot_ref,
                                           timeout=LATENCY_TIMEOUT)
        except ShardError as e:
            logger.debug("latency probe failed: %s", e)
            return None
        try:
            return float(res) if res is not None else None
        except (TypeError, ValueError):
            return None

    async def clone_bot(self, token: str, owner_id: int):
        """Route to the shard that will own this bot.

        Routing by ``owner_id`` is what keeps ``core.start_multi`` correct:
        the new bot must land in the same process as its tenant's other
        bots, or NC started later would only fan out to part of the fleet.

        Before routing, the token is checked against the WHOLE fleet, not just
        the destination shard. Telegram allows exactly one getUpdates poller
        per bot token: a second one does not merely fail, it makes the API
        return 409 Conflict to *both*, so a duplicate host silently kills the
        bot that was already working. Each shard only knows its own tokens, so
        this check has to happen here, where the snapshot covers every shard.
        """
        token = (token or "").strip()

        # The snapshot is refreshed ~1/s; force one now so a bot hosted moments
        # ago on another shard cannot slip through on stale data.
        try:
            await self._refresh()
        except Exception as e:
            logger.debug("pre-clone refresh failed: %s: %s", type(e).__name__, e)

        held_by = self._find_token_owner(token)
        if held_by is not None:
            return False, duplicate_host_message(held_by, owner_id,
                                                 self._ref_username(token)), None

        idx = self.plan.shard_for(owner_id)
        try:
            res = await self._call(idx, "clone_bot", token, owner_id,
                                   timeout=CLONE_TIMEOUT)
        except ShardUnavailable as e:
            logger.warning("clone routed to shard %d which is down: %s", idx, e)
            return False, (f"hosting shard {idx} is not responding — "
                           "please try again in a moment"), None
        await self._refresh()
        if isinstance(res, (list, tuple)) and len(res) >= 2:
            ok, msg = res[0], res[1]
            bot = res[2] if len(res) > 2 else None
            # The shard returns a {"__live__": ...} descriptor, not a Bot.
            # Rebuild a read-only stub so callers can still print a name.
            entry = self._by_ref.get(str(token).lower())
            stub = None
            if isinstance(bot, dict) or entry:
                src = entry or {}
                stub = _RemoteBot(src.get("bot_id") or (bot or {}).get("id"),
                                  src.get("username") or (bot or {}).get("__live__"),
                                  token)
            return ok, msg, stub
        return False, "clone failed — shard returned an unexpected result", None

    def _find_token_owner(self, token) -> Optional[int]:
        """Owner currently hosting ``token`` anywhere in the fleet, else None.

        Checks both the token->owner map and the ref index, because the index
        also keys on bot id and username and can hold an entry the map missed.
        """
        tok = str(token or "").strip()
        if not tok:
            return None
        try:
            if tok in self._owners:
                return int(self._owners[tok])
        except (TypeError, ValueError):
            pass
        entry = self._by_ref.get(tok.lower())
        if entry:
            try:
                return int(entry.get("owner_id"))
            except (TypeError, ValueError):
                return None
        return None

    def _ref_username(self, token) -> str:
        entry = self._by_ref.get(str(token or "").strip().lower()) or {}
        return entry.get("username") or ""

    def is_token_hosted(self, token) -> bool:
        """Fleet-wide duplicate check, exposed for callers that want to warn
        before attempting a host."""
        return self._find_token_owner(token) is not None

    async def unhost_bot(self, actor_uid, bot_ref, actor_is_admin=False):
        try:
            res = await self._call_for_ref(bot_ref, "unhost_bot", actor_uid,
                                           bot_ref, actor_is_admin, timeout=60.0)
        except ShardError as e:
            return False, f"that bot's hosting shard is offline ({type(e).__name__})"
        await self._refresh()
        return _as_ok_msg(res, f"could not unhost `{bot_ref}`")

    async def stop_bot(self, bot_ref):
        return await self._ref_op("stop_bot", bot_ref)

    async def start_bot(self, bot_ref):
        return await self._ref_op("start_bot", bot_ref)

    async def restart_bot(self, bot_ref):
        return await self._ref_op("restart_bot", bot_ref)

    async def _ref_op(self, op: str, bot_ref):
        try:
            res = await self._call_for_ref(bot_ref, op, bot_ref, timeout=60.0)
        except ShardError as e:
            return False, f"that bot's hosting shard is offline ({type(e).__name__})"
        await self._refresh()
        return _as_ok_msg(res, f"`{op}` failed for `{bot_ref}`")


def _as_ok_msg(res: Any, fallback: str) -> Tuple[bool, str]:
    """Normalise a shard's (ok, message) reply, tolerating a degraded result."""
    if isinstance(res, (list, tuple)) and len(res) >= 2:
        return bool(res[0]), str(res[1])
    if isinstance(res, (list, tuple)) and len(res) == 1:
        return bool(res[0]), fallback
    if isinstance(res, bool):
        return res, fallback
    return False, fallback


# asyncio holds only weak references to tasks; without this a refresh loop
# can be garbage collected mid-flight and the cache silently goes stale.
_KEEPALIVE: set = set()
