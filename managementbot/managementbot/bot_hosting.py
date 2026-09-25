"""BotHostManager — run many tenant-hosted polling bots in ONE process.

bbt.run_all_bots port, but every bot is owned by exactly one tenant and
every loop/task is partitioned per tenant (see hosted_bots.core).
"""
import asyncio
import json
import logging
import os
import random
import re
import time

from telegram.error import InvalidToken, TelegramError

from config import config
from hosted_bots import core
from hosted_bots.app import build_app
from tiers import bot_limit, is_premium

logger = logging.getLogger("supreme.host.manager")

EXTRA_BOTS_FILE = "extra_bots.txt"
CLONED_BOTS_FILE = "cloned_bots.json"

# staggering avoids Telegram reconnect storms on boot (real spacing + jitter)
STAGGER_SECONDS = 0.75
START_RETRIES = 3

MAX_CLONED_BOTS = max(1, int(os.getenv("MAX_CLONED_BOTS", "20")))

TOKEN_RE = re.compile(r"^\d{5,12}:[A-Za-z0-9_-]{35}$")


def looks_like_token(text: str) -> bool:
    """True when a pasted message is exactly a Telegram bot token."""
    return bool(TOKEN_RE.fullmatch((text or "").strip()))


class BotHostManager:
    def __init__(self, db=None):
        self.apps = []
        self.tokens = []
        self.owners = {}          # token -> owner_id
        self.running = False
        if db is not None:
            core.DB = db

    # ------------------------------------------------------------------ #
    # token discovery (hardcoded env + extra_bots.txt + cloned_bots.json)
    # ------------------------------------------------------------------ #
    def load_tokens(self):
        tokens = []
        for raw in os.environ.get("BOT_TOKENS", "").split(","):
            t = raw.strip()
            if t and t not in tokens:
                tokens.append(t)
        if os.path.exists(EXTRA_BOTS_FILE):
            with open(EXTRA_BOTS_FILE, encoding="utf-8") as f:
                for line in f:
                    t = line.strip()
                    if t and t not in tokens:
                        tokens.append(t)
        self.owners = {}          # everyone not in clones owns their token
        try:
            if os.path.exists(CLONED_BOTS_FILE):
                with open(CLONED_BOTS_FILE, encoding="utf-8") as f:
                    data = json.load(f)
                for record in data.get("bots", []):
                    token = str(record.get("token", "")).strip()
                    owner_id = int(record.get("owner_id", 0))
                    if token and owner_id:
                        if token not in tokens:
                            tokens.append(token)
                        self.owners[token] = owner_id
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as e:
            logger.error("could not load cloned bots: %s", type(e).__name__)
        # The management bot already polls the lead token — hosting it here
        # too would create two competing pollers. Only re-add it when a
        # cloned_bots.json record explicitly assigns an owner.
        if config.BOT_TOKEN in tokens and config.BOT_TOKEN not in self.owners:
            tokens.remove(config.BOT_TOKEN)
        self.tokens = tokens
        return tokens

    # ------------------------------------------------------------------ #
    # tenants
    # ------------------------------------------------------------------ #
    def owner_for_token(self, token) -> int:
        return self.owners.get(token, config.OWNER_ID)

    @property
    def tenant_count(self) -> int:
        return len(set(self.owners.values()) | {config.OWNER_ID})

    def tenant_bot_count(self, owner_id) -> int:
        return len(core.tenant_bots(owner_id))

    def tenant_ids(self) -> list:
        return sorted(set(self.owners.values()) | {config.OWNER_ID})

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def _start_one(self, app, owner_id, idx=0):
        await asyncio.sleep(idx * STAGGER_SECONDS + random.uniform(0, 0.3))
        for attempt in range(START_RETRIES):
            try:
                await app.initialize()
                await app.start()
                # Register before polling so the first incoming b! update
                # already has its dynamic tenant owner available to guards.
                core.register_bot(app.bot, owner_id)
                await app.updater.start_polling(
                    drop_pending_updates=True,
                    allowed_updates=["message", "callback_query"],
                    poll_interval=0.0,
                    timeout=10,
                )
            except InvalidToken:
                logger.error("invalid token for owner %s", owner_id)
                return False
            except Exception as e:
                logger.error("bot %s start attempt %d: %s",
                             app.bot.token[:10], attempt + 1, e)
                if attempt < START_RETRIES - 1:
                    await asyncio.sleep(0.04 * (attempt + 1))
                continue
            logger.info("bot %s online for owner %s",
                        app.bot.token[:10], owner_id)
            return True
        return False

    async def start_all(self):
        """Build + poll every tenant bot, then restore persisted loops."""
        if not self.tokens:
            self.load_tokens()
        if not self.tokens:
            logger.error("no hosted bot tokens found")
            return
        core.set_semaphore(asyncio.Semaphore(100))
        built = []                      # (token, app) — keep pairing exact
        for token in self.tokens:
            try:
                app = build_app(token)
            except (InvalidToken, TelegramError) as e:
                logger.error("build failed for bot %s: %s",
                             str(token)[:10], type(e).__name__)
                continue
            except Exception as e:
                logger.error("unexpected build error for bot %s: %s",
                             str(token)[:10], type(e).__name__)
                continue
            built.append((token, app))
        self.apps = [app for _, app in built]

        results = await asyncio.gather(*[
            self._start_one(app, self.owner_for_token(tok), i)
            for i, (tok, app) in enumerate(built)
        ])
        self.running = any(results)
        asyncio.create_task(core.watchdog_loop())
        for owner_id in self.tenant_ids():
            try:
                core.restore_active(owner_id)
            except Exception as e:
                logger.error("restore owner %s: %s", owner_id, e)
        logger.info("hosted bots ready: %d online", sum(1 for r in results
                                                        if r))

    async def stop_all(self):
        for app in self.apps:
            try:
                if app.updater.running:
                    await app.updater.stop()
                await app.stop()
                await app.shutdown()
            except Exception:
                pass
        self.apps.clear()
        core.TENANT_BOTS.clear()
        core.BOT_OWNERS.clear()
        core.TENANT_TASKS.clear()
        self.running = False

    def status_lines(self) -> list:
        out = []
        for owner_id in self.tenant_ids():
            bots = core.tenant_bots(owner_id)
            tasks = core.tenant_task_summary(owner_id)
            out.append(f"👤 owner {owner_id}: {len(bots)} bots, "
                       f"{len(tasks)} active loops")
            for feature, chat_id, count in tasks[:5]:
                out.append(f"   • {feature} @ {chat_id} ({count})")
        return out

    def _app_for_token(self, token) -> "object | None":
        for app in self.apps:
            try:
                if app.bot.token == token:
                    return app
            except Exception:
                continue
        return None

    def tenant_bot_list(self, owner_id) -> list:
        """Details (id, username, running, token) of one tenant's bots."""
        out = []
        for token, o in self.owners.items():
            if o != owner_id:
                continue
            app = self._app_for_token(token)
            if app is None:
                continue
            bot = app.bot
            out.append({
                "id": core.safe_bot_id(bot),
                "username": core.safe_bot_username(bot),
                "token": token,
                "running": bool(getattr(getattr(app, "updater", None),
                                        "running", False)),
            })
        out.sort(key=lambda b: (b["username"] or "") or str(b["id"] or ""))
        return out

    def find_bot(self, bot_ref) -> "tuple | None":
        """Locate a hosted bot by numeric id, @username or full token.

        Returns (token, app) or None. Never logs the reference.
        """
        ref = str(bot_ref or "").strip().lstrip("@").lower()
        if not ref:
            return None
        for token in list(self.tokens):
            app = self._app_for_token(token)
            if app is None:
                continue
            bot = app.bot
            bid = core.safe_bot_id(bot)
            uname = core.safe_bot_username(bot)
            if (ref == str(bid) or ref == token.lower()
                    or ref == str(token).split(":", 1)[0]
                    or (uname and ref == uname.lower())):
                return token, app
        return None

    def _unpersist_cloned_bot(self, token):
        records = []
        try:
            with open(CLONED_BOTS_FILE, encoding="utf-8") as f:
                records = json.load(f).get("bots", [])
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            records = []
        records = [r for r in records
                   if str(r.get("token", "")).strip() != token]
        tmp = CLONED_BOTS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"bots": records}, f, indent=2)
        os.replace(tmp, CLONED_BOTS_FILE)

    async def unhost_bot(self, actor_uid, bot_ref,
                         actor_is_admin=False) -> tuple:
        """Stop + remove one hosted bot.

        Returns (ok: bool, message: str). A non-admin actor may only
        remove a bot that they themselves hosted.
        """
        found = self.find_bot(bot_ref)
        if found is None:
            return False, (f"no hosted bot matches `{bot_ref}` — send its "
                           f"numeric ID, @username or the full token")
        token, app = found
        owner = self.owners.get(token, config.OWNER_ID)
        if not actor_is_admin and actor_uid != owner:
            return False, "you can only unhost bots that you hosted"
        name = f"@{core.safe_bot_username(app.bot)}" \
            if core.safe_bot_username(app.bot) \
            else str(token).split(":", 1)[0]
        try:
            if getattr(getattr(app, "updater", None), "running", False):
                await app.updater.stop()
            await app.stop()
            await app.shutdown()
        except Exception:
            pass
        try:
            self.apps.remove(app)
        except ValueError:
            pass
        try:
            self.tokens.remove(token)
        except ValueError:
            pass
        self.owners.pop(token, None)
        try:
            core.unregister_bot(app.bot)
        except Exception:
            pass
        try:
            self._unpersist_cloned_bot(token)
        except Exception as e:
            logger.error("unpersist unhost failed: %s", type(e).__name__)
        return True, f"bot {name} is now unhosted"

    # ------------------------------------------------------------------ #
    # per-bot lifecycle (stop / start / restart) for the mybots dashboard
    # ------------------------------------------------------------------ #
    async def stop_bot(self, bot_ref) -> tuple:
        """Stop polling ONE hosted bot (keeps it registered)."""
        found = self.find_bot(bot_ref)
        if found is None:
            return False, f"no hosted bot matches `{bot_ref}`"
        token, app = found
        try:
            if getattr(getattr(app, "updater", None), "running", False):
                await app.updater.stop()
            return True, f"bot `@{core.safe_bot_username(app.bot) or token.split(':', 1)[0]}` stopped"
        except Exception as e:
            logger.error("stop_bot failed: %s", type(e).__name__)
            return False, "stop failed — please retry"

    async def start_bot(self, bot_ref) -> tuple:
        """(Re)start polling ONE hosted bot that is currently stopped."""
        found = self.find_bot(bot_ref)
        if found is None:
            return False, f"no hosted bot matches `{bot_ref}`"
        token, app = found
        owner_id = self.owners.get(token, config.OWNER_ID)
        try:
            await app.initialize()
            await app.start()
            core.register_bot(app.bot, owner_id)
            await app.updater.start_polling(
                drop_pending_updates=True,
                allowed_updates=["message", "callback_query"],
                poll_interval=0.0,
                timeout=10,
            )
        except Exception as e:
            logger.error("start_bot failed: %s", type(e).__name__)
            return False, "start failed — please retry"
        return True, f"bot `@{core.safe_bot_username(app.bot) or token.split(':', 1)[0]}` is online"

    async def restart_bot(self, bot_ref) -> tuple:
        """Stop + restart one hosted bot's polling (keeps registration)."""
        found = self.find_bot(bot_ref)
        if found is None:
            return False, f"no hosted bot matches `{bot_ref}`"
        token, app = found
        try:
            if getattr(getattr(app, "updater", None), "running", False):
                await app.updater.stop()
            await app.restart()
        except Exception:
            pass
        return await self.start_bot(bot_ref)

    async def bot_latency_ms(self, bot_ref) -> "float | None":
        """Round-trip latency of one hosted bot to the Bot API (ms).

        Returns None when the bot cannot be reached. Only makes a
        lightweight getWebhookInfo request (getMe is cached by PTB).
        """
        found = self.find_bot(bot_ref)
        if found is None:
            return None
        _token, app = found
        try:
            t0 = time.perf_counter()
            await app.bot.get_webhook_info()
            return (time.perf_counter() - t0) * 1000
        except Exception:
            return None

    # ------------------------------------------------------------------ #
    # runtime cloning — add a bot token while the process is live
    # ------------------------------------------------------------------ #
    def _persist_cloned_bot(self, token, bot_id, owner_id):
        records = []
        try:
            with open(CLONED_BOTS_FILE, encoding="utf-8") as f:
                records = json.load(f).get("bots", [])
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            records = []
        records = [r for r in records
                   if str(r.get("token", "")).strip() != token]
        records.append({"token": token, "bot_id": bot_id,
                        "owner_id": owner_id})
        tmp = CLONED_BOTS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"bots": records}, f, indent=2)
        os.replace(tmp, CLONED_BOTS_FILE)

    async def clone_bot(self, token, owner_id):
        """Validate (getMe), start polling and persist one tenant bot.

        Returns (ok, message, bot). The token is never logged.
        """
        token = (token or "").strip()
        if not TOKEN_RE.fullmatch(token):
            return False, ("invalid token format — expected "
                           "123456789:AA..."), None
        if token in self.tokens:
            return False, "bot already hosted and running", None
        if len(self.owners) >= MAX_CLONED_BOTS:
            return False, f"clone limit reached ({MAX_CLONED_BOTS})", None
        limit = bot_limit(core.DB, owner_id)
        if core.tenant_bot_count(owner_id) >= limit:
            if is_premium(core.DB, owner_id):
                return False, f"your plan allows up to {limit} hosted bots", None
            return False, (f"Free trial allows up to {limit} hosted bot"
                           f"{'s' if limit != 1 else ''} — hosting more is "
                           f"only available for **Premium** users.\n"
                           f"Enter your Premium activation code to upgrade."), None
        app = build_app(token)
        try:
            await app.initialize()      # getMe: invalid token fails here
            await app.start()
            await app.updater.start_polling(
                drop_pending_updates=True,
                allowed_updates=["message", "callback_query"],
                poll_interval=0.0,
                timeout=10,
            )
        except TelegramError as e:
            code = getattr(e, "status_code", None)
            reason = (getattr(e, "message", "") or "").lower()
            try:
                await app.shutdown()
            except Exception:
                pass
            if code in (400, 401, 403) or "unauthorized" in reason \
                    or "token" in reason or "not found" in reason:
                return False, ("token rejected by Telegram — this is not a "
                               "working @BotFather bot token"), None
            return False, "verification failed — please try again", None
        except Exception as e:
            logger.error("clone failed owner %s: %s",
                         owner_id, type(e).__name__)
            try:
                await app.shutdown()
            except Exception:
                pass
            return False, f"start failed ({type(e).__name__})", None
        core.register_bot(app.bot, owner_id)
        self.apps.append(app)
        self.tokens.append(token)
        self.owners[token] = owner_id
        bot_id = core.safe_bot_id(app.bot) or token.split(":", 1)[0]
        try:
            self._persist_cloned_bot(token, bot_id, owner_id)
        except Exception as e:
            logger.error("persist clone failed: %s", type(e).__name__)
        name = f"@{core.safe_bot_username(app.bot)}" \
            if core.safe_bot_username(app.bot) \
            else token.split(":", 1)[0]
        return True, f"bot {name} is online", app.bot