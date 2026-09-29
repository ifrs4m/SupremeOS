"""``RemoteUserbotManager`` — a ``UserbotManager`` whose accounts live elsewhere.

Same contract as :class:`userbot_manager.UserbotManager` so
``management_bot.py`` runs unchanged under sharding: ``get_instance`` /
``list_instances`` / ``get_status`` stay synchronous and cache-backed,
while ``start_instance`` / ``stop_instance`` / ``restart_instance`` /
``remove_instance`` / ``create_instance`` perform a real IPC call.

Why a remote *client* is needed
-------------------------------
Three code paths in the management bot reach past the manager into the
account's live Telethon client:

* ``_relay_to_userbot``   — ``client.send_message`` / ``client.delete_messages``
* ``_run_bot_delete``     — ``BotDeleter(client)``
* ``_run_bot_creation``   — ``BotCreator(client, on_cooldown=...)``

A Telethon client cannot be pickled or shared between processes, and two
processes must never open the same ``.session`` file (they would fight over
the auth key and Telegram would revoke it). So the client stays in its shard
and ``RemoteClient`` forwards method calls to it.

That works because ``BotCreator``/``BotDeleter`` only ever use
``client.get_messages(chat, limit=N)`` and ``client.send_message(chat, text)``,
and only read ``.id`` / ``.text`` / ``.out`` / ``.sender_id`` / ``.buttons``
off the results — all plain data. ``RemoteClient.__getattr__`` forwards *any*
method, and the shard serialises the reply into dicts that are rebuilt here
as ``RemoteMessage`` / ``RemoteEntity`` stubs. The wizards therefore run in
the lead process, unchanged, against an account that lives in another one.

Exceptions cross the boundary intact: ``ShardClient`` is built with a
registry mapping remote type names to local classes, so
``bot_creator._safe_send``'s ``except FloodWaitError`` (which reads
``.seconds``) still fires correctly.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from config import config
from shard.ipc import ShardClient, ShardError, ShardUnavailable

logger = logging.getLogger("supreme.remote.manager")

SNAPSHOT_INTERVAL = float(os.getenv("SUPREME_SNAPSHOT_INTERVAL", "1.0"))

# create_instance is followed immediately by start_instance, which connects
# a Telethon client (DC handshake + auth key). That is not instant.
LIFECYCLE_TIMEOUT = 90.0
CLIENT_CALL_TIMEOUT = 60.0


# ---------------------------------------------------------------------- #
# stand-ins for Telethon objects
# ---------------------------------------------------------------------- #
class RemoteMessage:
    """Duck-types the ``telethon.tl.custom.Message`` attributes callers read."""

    def __init__(self, data: dict, client: "RemoteClient"):
        d = data or {}
        self.id = d.get("id")
        self.message_id = d.get("id")
        self.text = d.get("text")
        self.raw_text = d.get("raw_text", d.get("text"))
        self.message = d.get("text")
        self.out = bool(d.get("out"))
        self.sender_id = d.get("sender_id")
        self.chat_id = d.get("chat_id")
        self.date = d.get("date")
        self._buttons = d.get("buttons")
        self._client = client

    @property
    def buttons(self):
        if not self._buttons:
            return None
        return [[RemoteButton(b, self._client, self.id) for b in row]
                for row in self._buttons]

    def __getattr__(self, item):
        # Anything not modelled above is absent rather than silently wrong —
        # BotDeleter uses getattr(..., default) for its optional fields.
        raise AttributeError(item)

    def __repr__(self):
        return f"<RemoteMessage id={self.id}>"


class RemoteButton:
    """``BotDeleter`` clicks BotFather's inline confirmation button."""

    def __init__(self, data: dict, client: "RemoteClient", message_id):
        d = data or {}
        self.text = d.get("text")
        self.data = d.get("data")
        self._client = client
        self._message_id = message_id

    async def click(self, *args, **kwargs):
        return await self._client._call(
            "click_message_button", self._message_id, args, kwargs)

    def __repr__(self):
        return f"<RemoteButton {self.text!r}>"


class RemoteEntity:
    """User/Chat/Dialog stand-in — callers read ids and display names."""

    def __init__(self, data: dict):
        d = data or {}
        for key in ("id", "username", "first_name", "last_name", "title",
                    "name", "phone", "verified", "bot", "deleted"):
            setattr(self, key, d.get(key))

    def __getattr__(self, item):
        raise AttributeError(item)

    def __repr__(self):
        return f"<RemoteEntity id={self.id} name={self.name or self.title!r}>"


def _rebuild(value: Any, client: "RemoteClient") -> Any:
    """Turn the shard's serialised reply back into stub objects."""
    if isinstance(value, dict):
        kind = value.get("__t")
        if kind == "message":
            return RemoteMessage(value, client)
        if kind == "entity":
            return RemoteEntity(value)
        return {k: _rebuild(v, client) for k, v in value.items()}
    if isinstance(value, list):
        return [_rebuild(v, client) for v in value]
    return value


class RemoteClient:
    """Forwards arbitrary Telethon client calls to the owning shard."""

    def __init__(self, owner_id: int, shard_index: int, client: ShardClient):
        self._owner_id = owner_id
        self._shard_index = shard_index
        self._ipc = client

    async def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        raw = await self._ipc.call(
            "client_call", self._owner_id, method, list(args), kwargs,
            timeout=CLIENT_CALL_TIMEOUT)
        return _rebuild(raw, self)

    def __getattr__(self, method: str):
        if method.startswith("_"):
            raise AttributeError(method)

        async def _remote(*args, **kwargs):
            return await self._call(method, *args, **kwargs)

        _remote.__name__ = method
        return _remote

    def __repr__(self):
        return f"<RemoteClient owner={self._owner_id} shard={self._shard_index}>"


class RemoteTaskManager:
    """``inst.tasks`` — only ``active_keys()`` is read, from the snapshot."""

    def __init__(self, keys: List[tuple]):
        self._keys = list(keys or [])

    def active_keys(self) -> List[tuple]:
        out = []
        for row in self._keys:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                out.append((row[0], row[1]))
        return out

    def __repr__(self):
        return f"<RemoteTaskManager {len(self._keys)} active>"


class RemoteUserbotInstance:
    """Read-only view of a ``UserbotInstance`` living in another process.

    Attribute values come from the last snapshot, so ``inst.status`` may lag
    by up to ``SNAPSHOT_INTERVAL``. Every *mutation* goes through the
    manager's async methods, which force a refresh afterwards.
    """

    def __init__(self, data: dict, ipc: Optional[ShardClient], shard_index: int):
        d = data or {}
        self.owner_id = d.get("owner_id")
        self.status = d.get("status", "stopped")
        self.status_detail = d.get("status_detail", "")
        self.me_id = d.get("me_id") or 0
        self.me_name = d.get("me_name", "")
        self.phone = d.get("phone", "")
        self.api_id = d.get("api_id") or 0
        self.reconnects = d.get("reconnects", 0)
        self.connected_at = d.get("connected_at", 0.0)
        self._running = bool(d.get("running"))
        self.tasks = RemoteTaskManager(d.get("task_keys") or [])
        self.shard_index = shard_index
        self._ipc = ipc
        # A live client only exists when the shard says the account is
        # connected; otherwise callers' `getattr(inst, "client", None)`
        # guard must see None exactly as it would in-process.
        self.client = (RemoteClient(self.owner_id, shard_index, ipc)
                       if (ipc is not None and d.get("has_client")) else None)

    @property
    def running(self) -> bool:
        return self._running

    def status_dict(self) -> dict:
        return {"owner_id": self.owner_id, "status": self.status,
                "status_detail": self.status_detail, "me_id": self.me_id,
                "me_name": self.me_name, "phone": self.phone,
                "reconnects": self.reconnects,
                "uptime": max(0.0, time.time() - (self.connected_at or time.time()))
                if self.connected_at else 0.0}

    def __repr__(self):
        return f"<RemoteUserbotInstance owner={self.owner_id} {self.status}>"


# ---------------------------------------------------------------------- #
# the proxy manager
# ---------------------------------------------------------------------- #
class RemoteUserbotManager:
    def __init__(self, plan, clients: Dict[int, ShardClient]):
        self.plan = plan
        self._clients = dict(clients)
        self._task: Optional[asyncio.Task] = None
        self._instances: Dict[int, dict] = {}       # owner_id -> snapshot row
        self._shard_of: Dict[int, int] = {}         # owner_id -> shard index
        self._shard_alive: Dict[int, bool] = {}
        self.notifier = None
        self.refresh_count = 0
        self._last_refresh = 0.0

    # -- lifecycle ----------------------------------------------------- #
    def set_clients(self, clients: Dict[int, ShardClient]) -> None:
        self._clients = dict(clients)

    def set_notifier(self, fn) -> None:
        """Owner notifications are produced inside each shard (they own the
        account whose state changed), so the lead keeps this only for API
        compatibility with ``supreme.py``."""
        self.notifier = fn

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._refresh_loop(),
                                         name="remote-ub-refresh")
        _KEEPALIVE.add(self._task)
        self._task.add_done_callback(_KEEPALIVE.discard)
        await self._refresh()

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
                logger.debug("userbot cache refresh failed: %s", e)

    async def _refresh(self) -> None:
        if not self._clients:
            return
        results = await asyncio.gather(
            *[self._call(i, "snapshot", timeout=10.0) for i in sorted(self._clients)],
            return_exceptions=True)
        instances: Dict[int, dict] = {}
        shard_of: Dict[int, int] = {}
        alive: Dict[int, bool] = {}
        for idx, res in zip(sorted(self._clients), results):
            if isinstance(res, BaseException) or not isinstance(res, dict):
                alive[idx] = False
                continue
            alive[idx] = True
            for row in res.get("instances") or []:
                if not isinstance(row, dict):
                    continue
                try:
                    oid = int(row.get("owner_id"))
                except (TypeError, ValueError):
                    continue
                row["shard_index"] = idx
                instances[oid] = row
                shard_of[oid] = idx
        self._instances = instances
        self._shard_of = shard_of
        self._shard_alive = alive
        self._last_refresh = time.monotonic()
        self.refresh_count += 1

    # -- plumbing ------------------------------------------------------ #
    async def _call(self, shard_index: int, op: str, *args: Any,
                    timeout: Optional[float] = None, **kwargs: Any) -> Any:
        client = self._clients.get(shard_index)
        if client is None:
            raise ShardUnavailable(f"no userbot shard {shard_index}")
        return await client.call(op, *args, timeout=timeout, **kwargs)

    async def _broadcast(self, op: str, *args: Any,
                         timeout: Optional[float] = None) -> List[Any]:
        if not self._clients:
            return []
        return list(await asyncio.gather(
            *[self._call(i, op, *args, timeout=timeout)
              for i in sorted(self._clients)], return_exceptions=True))

    def _shard_for(self, owner_id: int) -> int:
        """Where this account lives: its last known shard, else the plan."""
        known = self._shard_of.get(owner_id)
        if known is not None and known in self._clients:
            return known
        return self.plan.shard_for(owner_id)

    # ------------------------------------------------------------------ #
    # UserbotManager-compatible surface
    # ------------------------------------------------------------------ #
    @property
    def instances(self) -> Dict[int, RemoteUserbotInstance]:
        return {oid: self._instance(oid, row)
                for oid, row in self._instances.items()}

    def _instance(self, owner_id: int, row: dict) -> RemoteUserbotInstance:
        idx = row.get("shard_index", self._shard_for(owner_id))
        return RemoteUserbotInstance(row, self._clients.get(idx), idx)

    def get_instance(self, owner_id: int) -> Optional[RemoteUserbotInstance]:
        try:
            oid = int(owner_id)
        except (TypeError, ValueError):
            return None
        row = self._instances.get(oid)
        return self._instance(oid, row) if row else None

    def list_instances(self) -> List[RemoteUserbotInstance]:
        return [self._instance(oid, row) for oid, row in self._instances.items()]

    def get_status(self, owner_id: int) -> dict:
        inst = self.get_instance(owner_id)
        if inst is None:
            return {"owner_id": owner_id, "status": "not_connected",
                    "status_detail": "", "me_id": 0, "me_name": "",
                    "reconnects": 0, "uptime": 0}
        return inst.status_dict()

    def summary(self) -> dict:
        rows = list(self._instances.values())
        return {
            "total": len(rows),
            "online": sum(1 for r in rows if r.get("status") == "online"),
            "stopped": sum(1 for r in rows if r.get("status") == "stopped"),
            "error": sum(1 for r in rows if r.get("status") == "error"),
            "auth_required": sum(1 for r in rows
                                 if r.get("status") == "authorization_required"),
            "shards": {str(i): bool(a) for i, a in sorted(self._shard_alive.items())},
            "refreshes": self.refresh_count,
        }

    # -- lifecycle ops (routed to the owning shard) -------------------- #
    def create_instance(self, owner_id: int, api_id=None, api_hash=None,
                        phone: str = "", session_file=None, status: str = "stopped"):
        """Synchronous in the original API — schedules the IPC call.

        Called from ``_finalize_login`` immediately before
        ``await self.manager.start_instance(owner)``, which routes to the
        same shard and blocks until the account is registered there. The
        fire-and-forget task is therefore not a race in practice, but it is
        held in ``_KEEPALIVE`` so it cannot be garbage collected first.
        """
        idx = self._shard_for(owner_id)
        client = self._clients.get(idx)
        if client is None:
            logger.warning("create_instance(%s): no shard %d", owner_id, idx)
            return None

        async def _do():
            try:
                await client.call("create_instance", owner_id, api_id, api_hash,
                                  phone, session_file, status,
                                  timeout=LIFECYCLE_TIMEOUT)
                await self._refresh()
            except ShardError as e:
                logger.warning("create_instance(%s) failed: %s", owner_id, e)

        try:
            task = asyncio.get_running_loop().create_task(_do())
        except RuntimeError:
            logger.warning("create_instance(%s): no running loop", owner_id)
            return None
        _KEEPALIVE.add(task)
        task.add_done_callback(_KEEPALIVE.discard)
        return None

    async def _lifecycle(self, op: str, owner_id: int) -> bool:
        idx = self._shard_for(owner_id)
        try:
            res = await self._call(idx, op, owner_id, timeout=LIFECYCLE_TIMEOUT)
        except ShardUnavailable as e:
            logger.warning("%s(%s): shard %d offline: %s", op, owner_id, idx, e)
            return False
        except ShardError as e:
            logger.warning("%s(%s) failed: %s", op, owner_id, e)
            return False
        finally:
            await self._refresh()
        return bool(res)

    async def start_instance(self, owner_id: int) -> bool:
        return await self._lifecycle("start_instance", owner_id)

    async def stop_instance(self, owner_id: int) -> bool:
        return await self._lifecycle("stop_instance", owner_id)

    async def restart_instance(self, owner_id: int) -> bool:
        return await self._lifecycle("restart_instance", owner_id)

    async def remove_instance(self, owner_id: int) -> bool:
        return await self._lifecycle("remove_instance", owner_id)

    async def disconnect_instance(self, owner_id: int) -> bool:
        return await self._lifecycle("disconnect_instance", owner_id)

    async def restore_accounts(self) -> None:
        await self._broadcast("restore_accounts", timeout=LIFECYCLE_TIMEOUT)
        await self._refresh()

    async def start_supervisor(self) -> None:
        await self._broadcast("start_supervisor", timeout=30.0)

    async def start_all(self) -> None:
        await self._broadcast("start_all", timeout=LIFECYCLE_TIMEOUT)
        await self._refresh()

    async def stop_all(self) -> None:
        await self._broadcast("stop_all", timeout=LIFECYCLE_TIMEOUT)
        await self._refresh()

    async def shutdown(self) -> None:
        await self.stop()
        await self._broadcast("shutdown", timeout=LIFECYCLE_TIMEOUT)


_KEEPALIVE: set = set()
