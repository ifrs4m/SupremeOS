"""Central multi-user userbot manager.

Architecture:
    ONE management bot -> MANY UserbotInstance (one Telegram client each).

Each instance owns its own:
    TelegramClient / session / API credentials / UserState / TaskManager /
    temp dir / runtime status.

The manager owns the mapping  owner_id -> UserbotInstance, restores every
valid session on startup and supervises reconnects per account
(bounded exponential backoff, crash isolation, no shared globals).
"""
import asyncio
import logging
import os
import random
import time

from telethon import TelegramClient
from telethon.errors import (FloodWaitError,
                             SessionPasswordNeededError, PhoneCodeExpiredError,
                             PhoneCodeInvalidError)
from telethon.errors import (AuthKeyUnregisteredError, SessionRevokedError)
from telethon.errors.rpcbaseerrors import UnauthorizedError

from config import config
from logger import get_logger
from modules.state import UserState
from session_manager import delete_session, session_path_for, temp_dir_for
from shard.topology import ShardPlan
from task_manager import TaskManager

logger = get_logger("supreme.manager")

# Account statuses (persisted in database.accounts.status)
STATUS_STOPPED = "stopped"
STATUS_STARTING = "starting"
STATUS_CONNECTING = "connecting"
STATUS_ONLINE = "online"
STATUS_OFFLINE = "offline"
STATUS_RECONNECTING = "reconnecting"
STATUS_AUTH_REQUIRED = "authorization_required"
STATUS_ERROR = "error"

# 401-family errors => session invalid/revoked, ask the user to re-login.
AUTH_TERMINAL_ERRORS = (UnauthorizedError, AuthKeyUnregisteredError,
                        SessionRevokedError)

# Feature modules shared by EVERY connected instance.
# A handler is registered once per client (guarded), never duplicated.
from modules import (aichat, autodelete, automation, fonts_cmd, groups, info,
                     insta, moderation, ncs, profile, reactions, replies,
                     reports, service_note, songs, superadmin, media_tools)

MODULES = [aichat, autodelete, automation, fonts_cmd, groups, info, insta,
           moderation, ncs, profile, reactions, replies, reports,
           service_note, songs, superadmin]
MODULES.append(media_tools)

# Module-level registry of every connected UserbotInstance (owner_id -> inst).
# Mirrors UserbotManager.instances so feature modules can reach OTHER accounts
# (e.g. mass-report across the whole SupremeOS platform).
INSTANCES: dict = {}


class UserbotInstance:
    """One Telegram account: one client, one state, one TaskManager."""

    def __init__(self, owner_id: int, db, api_id=None, api_hash=None, phone="",
                 session_file=None, status=STATUS_STOPPED,
                 client_factory=None, backoff_base=None, backoff_max=None):
        self.owner_id = owner_id
        self.db = db
        self.api_id = api_id
        self.api_hash = api_hash
        self.phone = phone or ""
        self.session_file = session_file or session_path_for(owner_id)
        self.session_path = self.session_file

        self.status = status
        self.status_detail = ""
        self.me_id = 0
        self.me_name = ""
        self.connected_at = 0.0
        self.reconnects = 0
        self._notify_disconnect_sent = False

        self.tasks = TaskManager()
        self.temp_dir = temp_dir_for(owner_id)
        self.state = None

        self.client = None
        self._client_factory = client_factory
        self._backoff_base = backoff_base if backoff_base is not None else config.RECONNECT_BACKOFF_BASE
        self._backoff_max = backoff_max if backoff_max is not None else config.RECONNECT_BACKOFF_MAX

        self._modules_registered = False
        self._running = False
        self._run_task = None
        self._gen = 0            # generation counter: stop-vs-supervisor race guard
        self._rt_err_count = 0   # consecutive RuntimeError/ValueError failures
        self._backoff = self._backoff_base
        self.notify = None  # async callable(text) -> None, wired by the manager

    # ------------------------------------------------------------------ #
    # construction
    # ------------------------------------------------------------------ #
    def build_state(self) -> UserState:
        if self.state is None:
            self.state = UserState(self.owner_id, self.db, self.temp_dir)
        return self.state

    def _make_client(self):
        if self._client_factory is not None:
            # Test hook / custom transport: factory builds the client itself.
            return self._client_factory(self.session_path, self.api_id, self.api_hash)
        api_id = self.api_id or config.DEFAULT_API_ID
        api_hash = self.api_hash or config.DEFAULT_API_HASH
        if not api_id or not api_hash:
            raise RuntimeError(
                f"account {self.owner_id}: no API credentials (set account-specific "
                "creds on login or DEFAULT_API_ID/DEFAULT_API_HASH in .env)")
        # Abridged framing = a few bytes less per MTProto packet + faster
        # keep-alive → slightly lower latency on the main loop.
        from telethon.network import ConnectionTcpAbridged
        return TelegramClient(
            self.session_path, api_id, api_hash,
            connection=ConnectionTcpAbridged,
            device_model="SUPREME-UB",
            app_version=getattr(config, "PLATFORM_VERSION", None) or "1.0",
            retry_delay=1,
            request_retries=2,
            connection_retries=5,
            timeout=10,
            auto_reconnect=True,
        )

    def _set_status(self, status: str, detail: str = ""):
        self.status = status
        self.status_detail = detail
        try:
            self.db.update_account_status(self.owner_id, status,
                                          self.me_id or None, self.me_name or None)
        except Exception:
            pass

    async def _notify_owner(self, text: str):
        if self.notify:
            try:
                await self.notify(text)
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # module registration (once per client, never duplicated)
    # ------------------------------------------------------------------ #
    async def register_modules(self):
        if self._modules_registered:
            return
        for mod in MODULES:
            try:
                await mod.register(self)
            except Exception as e:
                logger.error("USER:%s module %s failed: %s",
                             self.owner_id, mod.__name__, e)
        self._modules_registered = True
        logger.info("USER:%s registered %d modules", self.owner_id, len(MODULES))
        # global font: every outgoing message is rendered in the owner's font
        try:
            from modules.fonts_cmd import patch_client_font
            patch_client_font(self.client, self)
        except Exception as e:
            logger.error("USER:%s font patch failed: %s", self.owner_id, e)

    # ------------------------------------------------------------------ #
    # run loop (supervised reconnect, per account)
    # ------------------------------------------------------------------ #
    async def _run_loop(self):
        while self._running:
            try:
                if self.client is None:
                    self.client = self._make_client()
                self._set_status(STATUS_CONNECTING)
                await self.client.connect()
                if not await self.client.is_user_authorized():
                    self._set_status(STATUS_AUTH_REQUIRED,
                                     "session file present but not authorized")
                    await self._notify_owner(
                        "⚠️ Your Telegram session is no longer valid. "
                        "Use /connect to authorize again.")
                    break

                me = await self.client.get_me()
                self.me_id = me.id
                self.me_name = me.first_name or ""
                self.build_state()
                await self.register_modules()
                self.connected_at = time.time()
                self._set_status(STATUS_ONLINE)
                self._rt_err_count = 0
                self._backoff = self._backoff_base
                if self._notify_disconnect_sent:
                    self._notify_disconnect_sent = False
                    await self._notify_owner(
                        "✅ Your userbot **reconnected** and is running "
                        "normally again.")
                logger.info("USER:%s online as %s", self.owner_id, self.me_name)
                await self.client.run_until_disconnected()
            except asyncio.CancelledError:
                raise
            except AUTH_TERMINAL_ERRORS as e:
                self._set_status(STATUS_AUTH_REQUIRED, str(e)[:100])
                await self._notify_owner(
                    "⚠️ Your session was revoked or invalidated. Use /connect "
                    "to re-authorize your account.")
                break
            except (RuntimeError, ValueError) as e:
                # transient Telethon-internal errors: retry a few times before
                # declaring the account permanently ERROR (was: instant break)
                self._rt_err_count += 1
                if self._rt_err_count >= 3:
                    self._set_status(STATUS_ERROR, str(e)[:120])
                    logger.error("USER:%s terminal after %d runtime errors: %s",
                                 self.owner_id, self._rt_err_count, e)
                    break
                self.client = None  # force fresh client next attempt
                wait = min(2 * self._rt_err_count, 10)
                logger.warning("USER:%s runtime error (%d/3): %s — retry in %.0fs",
                               self.owner_id, self._rt_err_count, e, wait)
                await asyncio.sleep(wait)
            except Exception as e:
                if not self._running:
                    break
                was_online = self.status == STATUS_ONLINE
                wait = self._backoff
                self._backoff = min(self._backoff * 2, self._backoff_max)
                self._set_status(STATUS_RECONNECTING, str(e)[:100])
                logger.warning("USER:%s disconnected (%s) — reconnect in %.1fs",
                               self.owner_id, e, wait)
                if was_online:
                    self.reconnects += 1
                    if not self._notify_disconnect_sent:
                        self._notify_disconnect_sent = True
                        await self._notify_owner(
                            "⚠️ Your userbot **disconnected**.\n"
                            "🔄 Reconnecting automatically...")
                try:
                    await asyncio.sleep(wait + random.uniform(0, 1))
                except asyncio.CancelledError:
                    raise

        self.tasks.cancel_all()
        if self._running and self.status not in (STATUS_AUTH_REQUIRED, STATUS_ERROR):
            self._set_status(STATUS_OFFLINE)

    # ------------------------------------------------------------------ #
    # public lifecycle
    # ------------------------------------------------------------------ #
    async def start(self):
        """Start (or resume) this instance's supervised run loop."""
        if self._run_task and not self._run_task.done():
            return
        self._gen += 1
        self._running = True
        self._set_status(STATUS_STARTING)
        self._run_task = asyncio.create_task(self._run_loop(), name=f"ub:{self.owner_id}")
        self._run_task.add_done_callback(self._on_run_done)

    def _on_run_done(self, task: asyncio.Task):
        try:
            task.exception()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error("USER:%s run loop crashed: %s", self.owner_id, e)

    async def stop(self):
        """Temporarily stop: disconnect client, cancel tasks, KEEP session."""
        my_gen = self._gen
        self._running = False          # supervisor skips !_running instances
        self._set_status(STATUS_STOPPED)  # before any await — closes the race window
        task = self._run_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self._gen != my_gen:
            # a start() ran while we were awaiting (supervisor race) — the new
            # run owns this instance now; do NOT tear it down
            logger.info("USER:%s stop superseded by newer start — aborting teardown",
                        self.owner_id)
            return
        self._run_task = None
        self.tasks.cancel_all()
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:
                pass

    async def disconnect(self):
        """Alias of stop(): temporary disconnect, session retained."""
        await self.stop()
        self._set_status(STATUS_OFFLINE)

    async def restart(self):
        await self.stop()
        await self.start()

    async def remove(self):
        """Permanent removal: stop, delete session file, delete DB row."""
        await self.stop()
        delete_session(self.owner_id)
        try:
            self.db.delete_account(self.owner_id)
        except Exception:
            pass

    def status_dict(self) -> dict:
        uptime = int(time.time() - self.connected_at) if self.connected_at else 0
        return {
            "owner_id": self.owner_id,
            "status": self.status,
            "detail": self.status_detail,
            "me_id": self.me_id,
            "me_name": self.me_name,
            "phone": self.phone,
            "api_id": self.api_id,
            "session": os.path.basename(self.session_path),
            "uptime": uptime,
            "reconnects": self.reconnects,
            "active_tasks": self.tasks.count(),
            "safe_users": len(self.state.safe_users) if self.state else 0,
        }


class UserbotManager:
    """owner_id -> UserbotInstance. Owns restore, lifecycle, supervision."""

    def __init__(self, db, notifier=None, supervisor_interval: float = 30.0,
                 client_factory=None, backoff_base=None, backoff_max=None,
                 shard_index: int = 0, shard_count: int = 1, shard_map=None):
        self.db = db
        self.instances: dict = {}
        self.notifier = notifier  # async callable(owner_id, text)
        self.client_factory = client_factory  # test hook
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._supervisor_interval = supervisor_interval
        self._supervisor_task = None
        # Sharding: this manager restores/runs only the accounts whose
        # owner_id maps to shard_index. The defaults reproduce the original
        # single-process behaviour exactly (one shard owns everything), so
        # existing callers and the unit tests are unaffected.
        self.shard_index = max(0, int(shard_index))
        self.shard_count = max(1, int(shard_count))
        self.plan = ShardPlan(self.shard_count, shard_map)

    def set_notifier(self, fn):
        self.notifier = fn

    async def _notify(self, owner_id: int, text: str):
        if self.notifier:
            try:
                await self.notifier(owner_id, text)
            except Exception as e:
                logger.debug("notify failed for USER:%s: %s", owner_id, e)

    # ------------------------------------------------------------------ #
    # instance creation / lookup
    # ------------------------------------------------------------------ #
    def create_instance(self, owner_id: int, api_id=None, api_hash=None, phone="",
                        session_file=None, status=STATUS_STARTING,
                        client_factory=None) -> UserbotInstance:
        inst = UserbotInstance(
            owner_id, self.db,
            api_id=api_id, api_hash=api_hash, phone=phone,
            session_file=session_file, status=status,
            client_factory=client_factory or self.client_factory,
            backoff_base=self._backoff_base, backoff_max=self._backoff_max,
        )
        inst.notify = lambda text: self._notify(inst.owner_id, text)
        self.instances[owner_id] = inst
        INSTANCES[owner_id] = inst
        return inst

    def get_instance(self, owner_id: int):
        return self.instances.get(owner_id)

    def list_instances(self) -> list:
        return list(self.instances.values())

    def get_status(self, owner_id: int):
        inst = self.instances.get(owner_id)
        if not inst:
            return {"owner_id": owner_id, "status": "not_connected", "detail": "",
                    "me_id": 0, "me_name": "", "active_tasks": 0}
        return inst.status_dict()

    def summary(self) -> dict:
        counts = {}
        for inst in self.instances.values():
            counts[inst.status] = counts.get(inst.status, 0) + 1
        return {
            "total": len(self.instances),
            "by_status": counts,
            "online": counts.get(STATUS_ONLINE, 0),
        }

    # ------------------------------------------------------------------ #
    # lifecycle operations
    # ------------------------------------------------------------------ #
    async def start_instance(self, owner_id: int) -> bool:
        inst = self.instances.get(owner_id)
        if not inst:
            return False
        await inst.start()
        return True

    async def stop_instance(self, owner_id: int) -> bool:
        inst = self.instances.get(owner_id)
        if not inst:
            return False
        await inst.stop()
        return True

    async def disconnect_instance(self, owner_id: int) -> bool:
        inst = self.instances.get(owner_id)
        if not inst:
            return False
        await inst.disconnect()
        return True

    async def restart_instance(self, owner_id: int) -> bool:
        inst = self.instances.get(owner_id)
        if not inst:
            return False
        await inst.restart()
        return True

    async def remove_instance(self, owner_id: int) -> bool:
        inst = self.instances.get(owner_id)
        if not inst:
            return False
        await inst.remove()
        self.instances.pop(owner_id, None)
        INSTANCES.pop(owner_id, None)
        logger.info("USER:%s removed (logout complete)", owner_id)
        return True

    async def start_all(self):
        for inst in list(self.instances.values()):
            if inst.status in (STATUS_AUTH_REQUIRED, STATUS_ERROR):
                continue
            try:
                await inst.start()
            except Exception as e:
                logger.error("USER:%s failed to start: %s", inst.owner_id, e)

    async def stop_all(self):
        for inst in list(self.instances.values()):
            try:
                await inst.stop()
            except Exception as e:
                logger.error("USER:%s failed to stop: %s", inst.owner_id, e)

    # ------------------------------------------------------------------ #
    # startup restoration (all accounts, not just config.OWNER_ID)
    # ------------------------------------------------------------------ #
    async def restore_accounts(self):
        for row in self.db.all_accounts():
            owner_id = row["owner_id"]
            if owner_id in self.instances:
                continue
            # Sharded: skip accounts another process owns. A Telethon client
            # must never be opened twice on the same session file — the two
            # processes would fight over the auth key and Telegram would
            # revoke it, so this filter is a correctness gate, not just an
            # optimisation.
            if not self.plan.owns(owner_id, self.shard_index):
                continue
            session = row["session_file"] or session_path_for(owner_id)
            api_id = row["api_id"] or None
            api_hash = row["api_hash"] or None
            if not os.path.exists(session):
                # Session file lost -> needs re-login; keep row for status.
                self.create_instance(owner_id, api_id=api_id, api_hash=api_hash,
                                     phone=row["phone"] or "", session_file=session,
                                     status=STATUS_AUTH_REQUIRED)
                logger.info("USER:%s no session file — authorization required", owner_id)
                continue
            self.create_instance(owner_id, api_id=api_id, api_hash=api_hash,
                                 phone=row["phone"] or "", session_file=session,
                                 status=STATUS_STARTING)
            logger.info("USER:%s session found, restoring", owner_id)
        restored = sum(1 for i in self.instances.values()
                       if i.status != STATUS_AUTH_REQUIRED)
        logger.info("Restore done: %d instances (%d need authorization)",
                    len(self.instances), len(self.instances) - restored)
        await self.start_all()

    # ------------------------------------------------------------------ #
    # supervisor: keep every run loop alive, isolated per account
    # ------------------------------------------------------------------ #
    async def start_supervisor(self):
        if self._supervisor_task and not self._supervisor_task.done():
            return
        self._supervisor_task = asyncio.create_task(self._supervisor_loop(),
                                                    name="ub-supervisor")

    async def _supervisor_loop(self):
        while True:
            try:
                await asyncio.sleep(self._supervisor_interval)
            except asyncio.CancelledError:
                raise
            for inst in list(self.instances.values()):
                if not getattr(inst, "_running", False) or \
                        inst.status in (STATUS_STOPPED, STATUS_AUTH_REQUIRED, STATUS_ERROR):
                    continue
                task = inst._run_task
                if not task or task.done():
                    logger.warning("USER:%s run loop died — supervising restart",
                                   inst.owner_id)
                    try:
                        await inst.start()
                    except Exception as e:
                        logger.error("USER:%s supervisor restart failed: %s",
                                     inst.owner_id, e)

    # ------------------------------------------------------------------ #
    async def shutdown(self):
        if self._supervisor_task and not self._supervisor_task.done():
            self._supervisor_task.cancel()
            try:
                await self._supervisor_task
            except (asyncio.CancelledError, Exception):
                pass
        self._supervisor_task = None
        await self.stop_all()
        logger.info("Manager shutdown complete (%d instances stopped)",
                    len(self.instances))
