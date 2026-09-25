"""Shard roles — what each SUPREME worker process actually runs.

One process per role instance, each with its own asyncio event loop and
therefore its own CPU core:

    host-N   BotHostManager for the tenants hashing to N   (polling bots)
    ub-N     UserbotManager for the accounts hashing to N   (MTProto clients)
    lead     ManagementBot + remote proxies to every shard

Every role publishes the same small control-plane surface over
``shard.ipc`` so the supervisor and the lead can treat them uniformly:

    _ping / _stats      built into ShardServer
    snapshot            current state, for the lead's read-through cache
    <method>            the role manager's own public methods

Why ``snapshot`` exists separately from the methods
---------------------------------------------------
The lead's synchronous accessors (``find_bot``, ``tenant_bot_list``,
``inst.status``) cannot await, so they read a cache. ``snapshot`` is the
one op that fills it: a single small JSON document per shard, pulled once
per second, instead of an IPC round trip per dashboard render.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Dict, List, Optional

from config import config
from shard import registry
from shard.ipc import ShardServer, sanitize
from shard.topology import ShardPlan

logger = logging.getLogger("supreme.worker")

# Telethon messages carry a ``date`` as a datetime; JSON cannot hold one.
def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    try:
        return value.isoformat()
    except AttributeError:
        return str(value)


# ---------------------------------------------------------------------- #
# Telethon -> JSON
# ---------------------------------------------------------------------- #
def serialize_tl(obj: Any, depth: int = 0) -> Any:
    """Convert Telethon return values into JSON-safe stub descriptors.

    Only the attributes the management bot actually reads are carried:
    ``BotCreator``/``BotDeleter`` need ``Message.id/.text/.out/.sender_id/
    .buttons`` and ``_relay_to_userbot`` needs the sent message's ``.id``.
    Shipping whole TL objects would be both impossible (they are not JSON)
    and wasteful (a Message drags its peer, entities and media metadata).
    """
    if depth > 6:
        return None
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, bytes):
        return None                      # never ship session/auth material
    if isinstance(obj, (list, tuple)):
        return [serialize_tl(v, depth + 1) for v in obj]
    if isinstance(obj, dict):
        return {str(k): serialize_tl(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (set, frozenset)):
        return [serialize_tl(v, depth + 1) for v in obj]

    # Message-like: has .id and .text (or .message)
    if hasattr(obj, "id") and (hasattr(obj, "text") or hasattr(obj, "message")):
        return {
            "__t": "message",
            "id": _safe_attr(obj, "id"),
            "text": _safe_attr(obj, "text") or _safe_attr(obj, "message"),
            "raw_text": _safe_attr(obj, "raw_text"),
            "out": bool(_safe_attr(obj, "out")),
            "sender_id": _sender_id(obj),
            "chat_id": _chat_id(obj),
            "date": _iso(_safe_attr(obj, "date")),
            "buttons": _serialize_buttons(obj),
        }
    # Entity-like: user / chat / channel
    if hasattr(obj, "id") and (hasattr(obj, "username") or hasattr(obj, "first_name")
                               or hasattr(obj, "title")):
        return {
            "__t": "entity",
            "id": _safe_attr(obj, "id"),
            "username": _safe_attr(obj, "username"),
            "first_name": _safe_attr(obj, "first_name"),
            "last_name": _safe_attr(obj, "last_name"),
            "title": _safe_attr(obj, "title"),
            "name": (_safe_attr(obj, "first_name") or _safe_attr(obj, "title")
                     or _safe_attr(obj, "username")),
            "phone": _safe_attr(obj, "phone"),
            "verified": bool(_safe_attr(obj, "verified")),
            "bot": bool(_safe_attr(obj, "bot")),
        }
    return sanitize(obj)


def _safe_attr(obj: Any, name: str) -> Any:
    try:
        val = getattr(obj, name, None)
    except Exception:
        return None
    if callable(val):
        return None
    if isinstance(val, bytes):
        return None
    return val


def _sender_id(msg: Any) -> Any:
    sid = _safe_attr(msg, "sender_id")
    if sid is not None:
        return sid
    sender = _safe_attr(msg, "sender")
    return _safe_attr(sender, "id") if sender is not None else None


def _chat_id(msg: Any) -> Any:
    cid = _safe_attr(msg, "chat_id")
    if cid is not None:
        return cid
    chat = _safe_attr(msg, "chat")
    return _safe_attr(chat, "id") if chat is not None else None


def _serialize_buttons(msg: Any) -> Optional[List[List[dict]]]:
    """Inline keyboard as plain dicts — ``RemoteButton`` re-clicks by index."""
    try:
        rows = getattr(msg, "buttons", None)
    except Exception:
        return None
    if not rows:
        return None
    out: List[List[dict]] = []
    try:
        for row in rows:
            cells = []
            for btn in (row if isinstance(row, (list, tuple)) else [row]):
                cells.append({"text": _safe_attr(btn, "text"),
                              "data": None})   # .data is bytes; never shipped
            out.append(cells)
    except Exception:
        return None
    return out or None


# ---------------------------------------------------------------------- #
# host shard
# ---------------------------------------------------------------------- #
class HostShard:
    """Runs one slice of the hosted-bot fleet and serves its control plane."""

    ROLE = "host"

    def __init__(self, shard_index: int, shard_count: int, plan: ShardPlan,
                 db=None):
        self.shard_index = shard_index
        self.shard_count = shard_count
        self.plan = plan
        self.db = db
        self.name = f"host-{shard_index}"
        # Imported lazily so the supervisor can compute a shard plan without
        # paying for python-telegram-bot in every process.
        from bot_hosting import BotHostManager
        self.host = BotHostManager(db=db, shard_index=shard_index,
                                   shard_count=shard_count,
                                   shard_map=plan.shard_map)
        self.server = ShardServer(self.name)
        self._register_ops()

    def _register_ops(self) -> None:
        srv = self.server
        # Everything BotHostManager exposes publicly, minus the ones that
        # return live PTB objects (wrapped explicitly below).
        srv.register_object(self.host, names=[
            "load_tokens", "start_all", "stop_all", "status_lines",
            "tenant_bot_list", "tenant_ids", "tenant_bot_count",
            "owner_for_token", "stop_bot", "start_bot", "restart_bot",
            "unhost_bot", "bot_latency_ms",
        ])
        srv.op("snapshot")(self.snapshot)
        srv.op("clone_bot")(self.clone_bot)
        srv.op("find_bot")(self.find_bot)
        srv.op("tenant_task_summary")(self.tenant_task_summary)

    # -- ops ----------------------------------------------------------- #
    async def clone_bot(self, token: str, owner_id: int):
        """Wrap the manager so no live ``Bot`` object crosses the wire."""
        ok, msg, bot = await self.host.clone_bot(token, owner_id)
        descriptor = None
        if ok and bot is not None:
            from hosted_bots import core
            descriptor = {"bot_id": core.safe_bot_id(bot),
                          "username": core.safe_bot_username(bot)}
        return [ok, msg, descriptor]

    def find_bot(self, bot_ref):
        """Return ``(token, descriptor)`` instead of ``(token, Application)``."""
        found = self.host.find_bot(bot_ref)
        if not found:
            return None
        token, app = found
        from hosted_bots import core
        return [token, {"bot_id": core.safe_bot_id(app.bot),
                        "username": core.safe_bot_username(app.bot),
                        "running": bool(getattr(getattr(app, "updater", None),
                                                "running", False))}]

    def tenant_task_summary(self, owner_id):
        from hosted_bots import core
        return [list(row) for row in core.tenant_task_summary(owner_id)]

    def snapshot(self) -> dict:
        """Fleet state for the lead's cache. One small doc, pulled ~1/s."""
        from hosted_bots import core
        bots_by_owner: Dict[str, list] = {}
        task_summary: Dict[str, list] = {}
        bot_index: List[dict] = []

        for owner_id in self.host.tenant_ids():
            bots = self.host.tenant_bot_list(owner_id)
            bots_by_owner[str(owner_id)] = bots
            task_summary[str(owner_id)] = [list(r) for r in
                                           core.tenant_task_summary(owner_id)]
            for b in bots:
                token = str(b.get("token") or "")
                if not token:
                    continue
                bot_id = b.get("id")
                uname = b.get("username")
                # Every form BotHostManager.find_bot accepts, so the lead can
                # resolve a ref without an IPC round trip.
                refs = [token.lower()]
                if bot_id is not None:
                    refs.append(str(bot_id))
                    refs.append(token.split(":", 1)[0])
                if uname:
                    refs.append(str(uname).lower().lstrip("@"))
                bot_index.append({"refs": refs, "token": token,
                                  "bot_id": bot_id, "username": uname,
                                  "running": bool(b.get("running")),
                                  "owner_id": owner_id})

        return {
            "name": self.name,
            "shard_index": self.shard_index,
            "shard_count": self.shard_count,
            "pid": os.getpid(),
            "running": bool(self.host.running),
            "tokens": list(self.host.tokens),
            "owners": {str(k): int(v) for k, v in self.host.owners.items()},
            "tenant_ids": [int(o) for o in self.host.tenant_ids()],
            "tenant_bot_list": bots_by_owner,
            "task_summary": task_summary,
            "bot_index": bot_index,
            # A shard always reports itself, even with an empty fleet, so the
            # lead's health view can distinguish "shard up, nothing hosted"
            # from "shard missing".
            "status_lines": [
                f"🧩 {self.name}: {len(self.host.tokens)} bot(s), "
                f"{len(bots_by_owner)} tenant(s), pid {os.getpid()}"
            ] + self.host.status_lines(),
            "mem": _rss_mb(),
        }

    # -- lifecycle ----------------------------------------------------- #
    async def run(self) -> None:
        port = await self.server.start()
        registry.publish(self.name, self.ROLE, self.server.host, port,
                         self.shard_index, self.shard_count,
                         extra={"tokens": len(self.host.tokens)})
        logger.info("%s: IPC on %s:%d — %d token(s) assigned",
                    self.name, self.server.host, port, len(self.host.tokens))
        try:
            await self.host.start_all()
            await self.server.serve_forever()
        finally:
            try:
                await self.host.stop_all()
            except Exception as e:
                logger.warning("%s: stop_all failed: %s", self.name, e)
            # Shared aiohttp session for the Gemini path lives in this process;
            # close it so a restarting shard does not leak connectors.
            try:
                from hosted_bots.ai import close_ai_session
                await close_ai_session()
            except Exception as e:
                logger.debug("%s: AI session close failed: %s", self.name, e)
            registry.unpublish(self.name)


# ---------------------------------------------------------------------- #
# userbot shard
# ---------------------------------------------------------------------- #
class UbShard:
    """Runs one slice of the userbot accounts and serves their control plane."""

    ROLE = "ub"

    def __init__(self, shard_index: int, shard_count: int, plan: ShardPlan,
                 db=None, notifier=None):
        self.shard_index = shard_index
        self.shard_count = shard_count
        self.plan = plan
        self.db = db
        self.name = f"ub-{shard_index}"
        from userbot_manager import UserbotManager
        self.manager = UserbotManager(db=db, notifier=notifier,
                                      shard_index=shard_index,
                                      shard_count=shard_count,
                                      shard_map=plan.shard_map)
        self.server = ShardServer(self.name)
        self._register_ops()

    def _register_ops(self) -> None:
        srv = self.server
        srv.register_object(self.manager, names=[
            "start_instance", "stop_instance", "restart_instance",
            "remove_instance", "disconnect_instance", "restore_accounts",
            "start_supervisor", "start_all", "stop_all", "shutdown",
            "get_status", "summary",
        ])
        srv.op("snapshot")(self.snapshot)
        srv.op("create_instance")(self.create_instance)
        srv.op("client_call")(self.client_call)

    # -- ops ----------------------------------------------------------- #
    def create_instance(self, owner_id, api_id=None, api_hash=None,
                        phone: str = "", session_file=None,
                        status: str = "stopped"):
        inst = self.manager.create_instance(
            owner_id, api_id=api_id, api_hash=api_hash, phone=phone or "",
            session_file=session_file, status=status)
        return {"owner_id": owner_id,
                "created": inst is not None}

    async def client_call(self, owner_id: int, method: str,
                          args: Optional[list] = None,
                          kwargs: Optional[dict] = None) -> Any:
        """Invoke one method on an account's live Telethon client.

        This is what lets ``BotCreator`` / ``BotDeleter`` / the DM relay run
        in the lead process against an account whose client — and whose
        ``.session`` file — belongs to this shard.

        Raises whatever the real client raised; ``ShardServer`` captures the
        type name and scalar attributes so the lead can re-raise the actual
        class (``FloodWaitError.seconds`` in particular).
        """
        inst = self.manager.get_instance(owner_id)
        if inst is None:
            raise RuntimeError(f"no userbot instance for owner {owner_id} "
                               f"on shard {self.shard_index}")
        client = getattr(inst, "client", None)
        if client is None:
            raise RuntimeError(f"userbot for owner {owner_id} is not connected")

        if method == "click_message_button":
            return serialize_tl(await self._click_button(client, args or []))

        fn = getattr(client, method, None)
        if fn is None or not callable(fn):
            raise AttributeError(f"client has no method {method!r}")
        result = fn(*(args or []), **(kwargs or {}))
        if asyncio.iscoroutine(result) or asyncio.isfuture(result):
            result = await result
        return serialize_tl(result)

    async def _click_button(self, client, args: list) -> Any:
        """Re-fetch the message here and click, since buttons are not serialisable."""
        if not args:
            raise ValueError("click_message_button needs a message id")
        message_id = args[0]
        extra = args[1] if len(args) > 1 else []
        chat = None
        for candidate in (getattr(client, "_botfather_chat", None), "BotFather"):
            if candidate is not None:
                chat = candidate
                break
        msg = await client.get_messages(chat, ids=message_id)
        if msg is None:
            raise RuntimeError(f"message {message_id} no longer available")
        return await msg.click(*(extra or []))

    def snapshot(self) -> dict:
        """Account state for the lead's cache."""
        instances: List[dict] = []
        for inst in self.manager.list_instances():
            try:
                tasks = inst.tasks.active_keys()
            except Exception:
                tasks = []
            instances.append({
                "owner_id": int(getattr(inst, "owner_id", 0) or 0),
                "status": getattr(inst, "status", "stopped"),
                "status_detail": getattr(inst, "status_detail", "") or "",
                "me_id": int(getattr(inst, "me_id", 0) or 0),
                "me_name": getattr(inst, "me_name", "") or "",
                "phone": getattr(inst, "phone", "") or "",
                "api_id": int(getattr(inst, "api_id", 0) or 0),
                "reconnects": int(getattr(inst, "reconnects", 0) or 0),
                "connected_at": float(getattr(inst, "connected_at", 0.0) or 0.0),
                "running": bool(getattr(inst, "_running", False)),
                # A remote client is only offered when the account is truly
                # connected — otherwise the lead's `client is None` guards
                # would see a stub and try to drive a dead session.
                "has_client": getattr(inst, "client", None) is not None,
                "task_keys": [list(k) for k in (tasks or [])],
            })
        return {
            "name": self.name,
            "shard_index": self.shard_index,
            "shard_count": self.shard_count,
            "pid": os.getpid(),
            "instances": instances,
            "mem": _rss_mb(),
        }

    # -- lifecycle ----------------------------------------------------- #
    async def run(self) -> None:
        port = await self.server.start()
        await self.manager.restore_accounts()
        registry.publish(self.name, self.ROLE, self.server.host, port,
                         self.shard_index, self.shard_count,
                         extra={"accounts": len(self.manager.instances)})
        logger.info("%s: IPC on %s:%d — %d account(s) assigned",
                    self.name, self.server.host, port,
                    len(self.manager.instances))
        try:
            await self.manager.start_supervisor()
            await self.server.serve_forever()
        finally:
            try:
                await self.manager.shutdown()
            except Exception as e:
                logger.warning("%s: shutdown failed: %s", self.name, e)
            registry.unpublish(self.name)


def _rss_mb() -> Optional[float]:
    try:
        with open("/proc/self/statm", encoding="ascii") as f:
            pages = int(f.read().split()[1])
        return round(pages * os.sysconf("SC_PAGE_SIZE") / 1048576, 1)
    except Exception:
        return None
