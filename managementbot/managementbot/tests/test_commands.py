"""`!`-prefix command tests: dispatch, help (monospace click-to-copy),
args parsing, prefill connect, masking and lifecycle feedback.

Uses mock Telegram — no network.
"""
import asyncio
import html
import json
import sys
import time
import unittest
from collections import Counter
from datetime import datetime as Datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import management_bot as mb
from config import config as cfg
from modules.texts import font2, font3
from security import mask_phone
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telethon.errors import (PhoneCodeExpiredError,
                             PhoneCodeInvalidError)
from userbot_manager import STATUS_ONLINE

A = 1001
OTHER = 2002
OWNER = 777777


def LBL(i):
    """Expected SOS label for ticket id i created today."""
    return f"SOS-{Datetime.now():%d%m}-{i}"


CAPTURED = []


class FakeMessage:
    _seq = 0

    def __init__(self, text="", chat_id=123):
        FakeMessage._seq += 1
        self.text = text
        self.chat_id = chat_id
        self.message_id = FakeMessage._seq
        self.replies = []
        self.last_kwargs = {}

    async def reply_text(self, text, **kwargs):
        CAPTURED.append(text)
        self.replies.append(text)
        self.last_kwargs = kwargs
        return SimpleNamespace(text=text, message_id=5, chat_id=self.chat_id)


class FakeUpdate:
    def __init__(self, user_id, chat_id, text=""):
        self.effective_user = SimpleNamespace(id=user_id)
        self.effective_chat = SimpleNamespace(id=chat_id, type="private")
        self.message = FakeMessage(text)
        self.effective_message = self.message


class FakeQuery:
    def __init__(self, user_id, data, message):
        self.from_user = SimpleNamespace(id=user_id)
        self.data = data
        self.message = message

    async def answer(self):
        pass


class FakeLoginClient:
    instances = []
    code_requests = []

    def __init__(self, session_path, api_id, api_hash):
        self.session_path = session_path
        self.api_id = api_id
        self.api_hash = api_hash
        self.requested_phone = None
        self.fail_sign_in = None
        FakeLoginClient.instances.append(self)

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def send_code_request(self, phone):
        self.requested_phone = phone
        FakeLoginClient.code_requests.append(phone)
        return SimpleNamespace(phone_code_hash="h%d" % len(
            FakeLoginClient.code_requests))

    async def sign_in(self, **kwargs):
        if self.fail_sign_in is not None:
            raise self.fail_sign_in
        return SimpleNamespace(ok=True)

    async def get_me(self):
        return SimpleNamespace(id=1, first_name="U")


class FakeDB:
    def __init__(self):
        self.sudos = set()
        self.restricted = set()
        self.premium = set()
        self.starts = {}
        self._premium_until = {}
        self._trial_started = {}   # uid -> iso or None (None disables trial)
        self._owners = {}
        self._tickets = {}
        self._settings = {}
        self._profiles = {}        # uid -> {"username": ..., "first_name": ...}
        self._accounts = {}        # owner_id -> saved account row
        self._next_ticket = 1
        self._referrals = {}       # (referrer, referred) -> True (like a set)
        self._referral_total = {}  # uid -> int
        self._trial_bonus = {}     # uid -> seconds
        self._premium_ref_pending = {}  # uid -> int
        self._premium_extended = {}  # uid -> seconds added (for test verification)

    def upsert_user(self, uid, username="", first_name=""):
        self._profiles[uid] = {"username": username or "",
                               "first_name": first_name or ""}

    def set_restricted(self, uid, on):
        if on:
            self.restricted.add(uid)
        else:
            self.restricted.discard(uid)

    def get_tier_state(self, uid):
        return {"trial_started_at": self._trial_started.get(uid),
                "premium_until": self._premium_until.get(uid),
                "is_premium": uid in self.premium}

    def set_premium_until(self, uid, until_iso=None):
        if until_iso:
            self.premium.add(uid)
            self._premium_until[uid] = until_iso
        else:
            self.premium.discard(uid)
            self._premium_until.pop(uid, None)

    def get_settings(self, uid):
        return dict(self._settings.get(uid, {}))

    def save_settings(self, uid, data):
        self._settings[uid] = dict(data)

    def audit(self, actor_id, action, target="", detail=None):
        self._audit = getattr(self, "_audit", [])
        self._audit.append((actor_id, action, target, detail))

    def audit_log(self, limit=30):
        return [dict(actor_id=a, action=b, target=c, detail=d, created_at="-")
                for (a, b, c, d) in getattr(self, "_audit", [])][:limit]

    def save_account(self, owner_id, api_id=0, api_hash="", phone="",
                     session_file="", status="created", me_id=0,
                     me_name="", twofa=""):
        self._accounts[owner_id] = {
            "owner_id": owner_id, "api_id": api_id, "api_hash": api_hash,
            "phone": phone, "session_file": session_file, "status": status,
            "me_id": me_id, "me_name": me_name, "twofa": twofa or "",
        }

    def get_account(self, owner_id):
        row = self._accounts.get(owner_id)
        if row is None:
            return None
        return dict(row)

    def is_sudo(self, uid):
        return uid in self.sudos

    def is_restricted(self, uid):
        return uid in self.restricted

    def is_premium(self, uid):
        return uid in self.premium

    def premium_until(self, uid):
        return self._premium_until.get(uid)

    def trial_started_at(self, uid):
        return self._trial_started.get(uid, Datetime.now().isoformat())

    def is_dynamic_owner(self, uid):
        return uid in self._owners

    def all_owners(self):
        return [{"telegram_id": u} for u in self._owners]

    def add_owner(self, uid, added_by=0):
        self._owners[uid] = added_by
        return True

    def start_trial(self, uid, reset_days=90):
        if self._trial_started.get(uid):
            return False
        self._trial_started[uid] = Datetime.now().isoformat()
        return True

    def remove_owner(self, uid):
        return self._owners.pop(uid, None) is not None

    def create_activation_code(self, target, created_by):
        return f"SUPREME-ABCDEF-{target:06X}"

    def lookup_code(self, code):
        return None

    def consume_code(self, code, used_by):
        return False

    def record_start(self, uid):
        self.starts.setdefault(uid, 0)
        self.starts[uid] += 1

    def count_starts(self):
        return len(self.starts)

    def all_starts(self):
        rows = []
        for u in sorted(self.starts):
            p = self._profiles.get(u, {})
            rows.append({"user_id": u, "first_started_at": "-",
                         "username": p.get("username", ""),
                         "first_name": p.get("first_name", "")})
        return rows

    # ---------- referral helpers (for tests) ----------
    def record_referral(self, referrer_id, referred_id):
        if referrer_id == referred_id:
            return False
        key = (referrer_id, referred_id)
        if key in self._referrals:
            return False
        self._referrals[key] = True
        self.upsert_user(referred_id)
        return True

    def has_referral(self, referred_id):
        return any(r == referred_id for _, r in self._referrals)

    def referral_count(self, referrer_id):
        return sum(1 for ref, _ in self._referrals.items() if ref[0] == referrer_id)

    def referral_rows(self, referrer_id, limit=25):
        rows = [{"referrer_id": ref, "referred_id": r}
                for (ref, r) in sorted(self._referrals, reverse=True)
                if ref == referrer_id]
        return rows[:limit]

    def referral_total(self, uid):
        return self._referral_total.get(uid, 0)

    def bump_referral_total(self, uid, n=1):
        cur = self._referral_total.get(uid, 0) + int(n)
        self._referral_total[uid] = cur
        return cur

    def add_trial_bonus(self, uid, seconds):
        self._trial_bonus[uid] = self._trial_bonus.get(uid, 0) + int(seconds)

    def trial_bonus_seconds(self, uid):
        return self._trial_bonus.get(uid, 0)

    def set_trial_bonus(self, uid, seconds):
        self._trial_bonus[uid] = int(seconds)

    def premium_ref_pending(self, uid):
        return self._premium_ref_pending.get(uid, 0)

    def set_premium_ref_pending(self, uid, n):
        self._premium_ref_pending[uid] = int(n)

    def extend_premium(self, uid, seconds):
        from datetime import datetime, timedelta
        now = datetime.now()
        until_str = self.premium_until(uid)
        base = now
        if until_str:
            try:
                base = max(now, datetime.fromisoformat(until_str))
            except (ValueError, TypeError):
                base = now
        new_until = (base + timedelta(seconds=int(seconds))).replace(microsecond=0).isoformat()
        self.set_premium_until(uid, new_until)
        self._premium_extended[uid] = self._premium_extended.get(uid, 0) + int(seconds)

    # ---- support tickets ----
    def create_ticket(self, user_id, kind, category, priority, message, context):
        tid = self._next_ticket
        self._next_ticket += 1
        self._tickets[tid] = {
            "id": tid, "user_id": user_id, "kind": kind,
            "category": category, "priority": priority, "message": message,
            "context": json.dumps(context, ensure_ascii=False),
            "status": "open", "escalated": 0, "assigned": None,
            "replies": "[]", "created_at": Datetime.now().isoformat(),
            "updated_at": Datetime.now().isoformat(),
        }
        return tid

    def get_ticket(self, ticket_id):
        return self._tickets.get(ticket_id)

    def open_ticket_for_user(self, user_id):
        for t in self._tickets.values():
            if t["user_id"] == user_id and t["status"] == "open":
                return t
        return None

    def open_ticket_for_user_kind(self, user_id, kind):
        for t in self._tickets.values():
            if t["user_id"] == user_id and t["status"] == "open" \
                    and t["kind"] == kind:
                return t
        return None

    def _tickets_filtered(self, filters=None):
        f = filters or {}
        rows = [t for t in self._tickets.values()
                if t["status"] == "open"]
        if f.get("priority"):
            rows = [t for t in rows
                    if t["priority"] == f["priority"]]
        if f.get("unassigned"):
            rows = [t for t in rows if t["assigned"] is None]
        if f.get("user_id"):
            rows = [t for t in rows if t["user_id"] == f["user_id"]]
        if f.get("assigned"):
            rows = [t for t in rows if t["assigned"] == f["assigned"]]
        rows.sort(key=lambda t: ({"urgent": 0, "high": 1}.get(
            t["priority"], 2), t["id"]))
        return rows

    def open_tickets(self, limit=None, offset=0, filters=None):
        rows = self._tickets_filtered(filters)
        if limit is not None:
            rows = rows[int(offset):int(offset) + int(limit)]
        return rows

    def count_open_tickets(self, filters=None):
        return len(self._tickets_filtered(filters))

    def count_user_tickets(self, user_id):
        return sum(1 for t in self._tickets.values()
                   if t["user_id"] == user_id)

    def user_tickets(self, user_id):
        return [t for t in sorted(self._tickets.values(),
                                  key=lambda t: t["id"], reverse=True)
                if t["user_id"] == user_id]

    def append_ticket_reply(self, ticket_id, by_id, text):
        t = self._tickets.get(ticket_id)
        if not t:
            return
        replies = json.loads(t["replies"] or "[]")
        replies.append({"by": by_id, "text": text,
                        "at": Datetime.now().isoformat()})
        t["replies"] = json.dumps(replies, ensure_ascii=False)

    def assign_ticket(self, ticket_id, owner_id):
        t = self._tickets.get(ticket_id)
        if t:
            t["assigned"] = owner_id

    def set_ticket_priority(self, ticket_id, priority):
        t = self._tickets.get(ticket_id)
        if t:
            t["priority"] = priority

    def mark_ticket_escalated(self, ticket_id):
        t = self._tickets.get(ticket_id)
        if t:
            t["escalated"] = 1

    def close_ticket(self, ticket_id, by_id):
        t = self._tickets.get(ticket_id)
        if t:
            t["status"] = "closed"
            t["assigned"] = t["assigned"] or by_id

    def unresponded_tickets(self, hours):
        return [t for t in self._tickets.values()
                if t["status"] == "open" and not t["escalated"]
                and json.loads(t["replies"] or "[]") == []]


class FakeManager:
    def __init__(self):
        self.instances = {}
        self.calls = []

    class FakeClient:
        def __init__(self):
            self.sent = []
            self.deleted = []

        async def send_message(self, chat_id, text):
            self.sent.append((chat_id, text))
            return SimpleNamespace(id=len(self.sent))

        async def delete_messages(self, chat_id, ids):
            self.deleted.append((chat_id, list(ids)))

    def _mk(self, owner_id, status, phone="", api_id=0, me_name="", detail=""):
        return SimpleNamespace(owner_id=owner_id, status=status, me_name=me_name,
                               phone=phone, api_id=api_id, me_id=owner_id,
                               session="user_x.session", uptime=120,
                               reconnects=0, safe_users=0,
                               active_tasks=0, detail=detail,
                               client=self.FakeClient())

    def get_instance(self, uid):
        return self.instances.get(uid)

    def get_status(self, uid):
        inst = self.instances.get(uid)
        if not inst:
            return {"status": "not_connected", "detail": "", "me_id": 0,
                    "me_name": "", "active_tasks": 0}
        return {"owner_id": inst.owner_id, "status": inst.status,
                "detail": inst.detail, "me_id": inst.me_id,
                "me_name": inst.me_name, "phone": inst.phone,
                "api_id": inst.api_id, "session": inst.session,
                "uptime": inst.uptime,
                "reconnects": getattr(inst, "reconnects", 0),
                "safe_users": getattr(inst, "safe_users", 0),
                "active_tasks": inst.active_tasks}

    def summary(self):
        counts = Counter(i.status for i in self.instances.values())
        return {"total": len(self.instances), "by_status": dict(counts),
                "online": counts.get("online", 0)}

    def list_instances(self):
        return list(self.instances.values())

    def create_instance(self, owner_id, api_id=0, api_hash="", phone="",
                        session_file=""):
        self.calls.append(("create", owner_id))
        self.instances[owner_id] = self._mk(
            owner_id, "created", phone=phone, api_id=api_id or 0,
            detail=session_file)

    async def start_instance(self, uid):
        self.calls.append(("start", uid))
        self.instances[uid].status = "starting"
        return True

    async def stop_instance(self, uid):
        self.calls.append(("stop", uid))
        self.instances[uid].status = "stopped"
        return True

    async def restart_instance(self, uid):
        self.calls.append(("restart", uid))
        self.instances[uid].status = "starting"
        return True

    async def remove_instance(self, uid):
        self.instances.pop(uid, None)
        return True


class FakeApp:
    """Minimal stand-in for the PTB Application (wizard edits + support)."""

    def __init__(self):
        self.bot = FakeBot()


class FakeBot:
    def __init__(self):
        self.edited = []
        self.stripped = []
        self.sent = []
        self.sent_kwargs = []
        self.deleted = []

    async def get_me(self):
        return SimpleNamespace(username="FakeBot", id=888888,
                              first_name="Fake", last_name="Bot")

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True

    async def edit_message_text(self, text, **kwargs):
        self.edited.append((text, kwargs))
        return SimpleNamespace(message_id=5)

    async def edit_message_reply_markup(self, chat_id, message_id,
                                        reply_markup=None):
        self.stripped.append((chat_id, message_id))
        return True

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))
        self.sent_kwargs.append(kwargs)
        return SimpleNamespace(message_id=99, chat_id=chat_id)

    async def get_me(self):
        return SimpleNamespace(id=1, username="probe")


class FakeHost:
    """Minimal stand-in for BotHostManager (tenant views + unhost)."""

    def __init__(self):
        self.tenants = [OWNER]
        self.bots = []            # [{owner,id,username,running,token}]
        self.unhost_calls = []

    def tenant_ids(self):
        return list(self.tenants)

    def tenant_bot_list(self, owner_id):
        return [b for b in self.bots if b["owner"] == owner_id]

    def tenant_bot_count(self, owner_id):
        return len(self.tenant_bot_list(owner_id))

    def tenant_task_summary(self, owner_id):
        """Mirrors BotHostManager.tenant_task_summary, which is what the
        management bot now calls instead of reading hosted_bots.core directly
        (that dict is empty in the lead process under sharding). A test double
        that lacks it hides the very routing these views depend on."""
        from hosted_bots import core
        return list(core.tenant_task_summary(owner_id))

    def find_bot(self, bot_ref):
        for b in self.bots:
            if (b.get("username") or "") == bot_ref \
                    or str(b.get("id") or "") == bot_ref:
                return (b["token"], SimpleNamespace(
                    bot=SimpleNamespace(id=b.get("id"), username=b.get("username")),
                    updater=SimpleNamespace(running=b["running"])))
        return None

    def owner_for_token(self, token):
        for b in self.bots:
            if b["token"] == token:
                return b["owner"]
        return OWNER

    async def stop_bot(self, bot_ref):
        for b in self.bots:
            if (b.get("username") or "") == bot_ref \
                    or str(b.get("id") or "") == bot_ref:
                if b["running"]:
                    b["running"] = False
                    return True, f"bot @{b.get('username') or b['id']} stopped"
                return True, f"bot @{b.get('username') or b['id']} already stopped"
        return False, "no hosted bot matches"

    async def start_bot(self, bot_ref):
        for b in self.bots:
            if (b.get("username") or "") == bot_ref \
                    or str(b.get("id") or "") == bot_ref:
                if not b["running"]:
                    b["running"] = True
                    return True, f"bot @{b.get('username') or b['id']} online"
                return True, f"bot @{b.get('username') or b['id']} already running"
        return False, "no hosted bot matches"

    async def restart_bot(self, bot_ref):
        ok, msg = await self.stop_bot(bot_ref)
        if not ok:
            return ok, msg
        ok, msg = await self.start_bot(bot_ref)
        return ok, msg or "restarted"

    async def unhost_bot(self, actor_uid, bot_ref, actor_is_admin=False):
        self.unhost_calls.append((actor_uid, bot_ref, actor_is_admin))
        return True, "bot @x is now unhosted"


class CommandsTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        CAPTURED.clear()
        FakeLoginClient.instances = []
        FakeLoginClient.code_requests = []
        self._orig_owner = (cfg.OWNER_ID, cfg.OWNER_IDS)
        cfg.OWNER_ID = OWNER
        cfg.OWNER_IDS = [str(OWNER)]
        self.db = FakeDB()
        self.manager = FakeManager()
        self.bot = mb.ManagementBot(self.db, self.manager)
        self.real_cls = mb.TelegramClient
        mb.TelegramClient = FakeLoginClient

    async def asyncTearDown(self):
        mb.TelegramClient = self.real_cls
        cfg.OWNER_ID, cfg.OWNER_IDS = self._orig_owner

    def upd(self, uid, text=""):
        return FakeUpdate(uid, uid, text)

    # ---------------------------------------------------------------- #
    # !help — every command, monospace, one per line, click-to-copy
    # ---------------------------------------------------------------- #
    async def test_bang_help_shows_every_command_click_to_copy(self):
        await self.bot._on_bang(self.upd(A, "!help"), None)
        text = CAPTURED[-1]
        lines = [ln for ln in text.splitlines() if ln.startswith("<code>!")]
        self.assertEqual(len(lines), len(mb.HELP_USER) + len(mb.HELP_PREMIUM),
                         "every user command on its own monospace line")
        for name, _desc in mb.HELP_USER + mb.HELP_PREMIUM:
            self.assertIn(f"<code>!{html.escape(name)}</code>", text)
        self.assertNotIn("/help", text, "help must advertise the ! prefix")

    async def test_help_sections(self):
        await self.bot._on_bang(self.upd(A, "!help user"), None)
        text = CAPTURED[-1]
        self.assertIn("<code>!connect</code>", text)
        self.assertNotIn("<code>!users</code>", text, "owner section hidden in user view")

        await self.bot._on_bang(self.upd(A, "!help owner"), None)
        self.assertIn(font3("Owner only"), CAPTURED[-1])

        await self.bot._on_bang(self.upd(OWNER, "!help"), None)
        text = CAPTURED[-1]
        self.assertIn("<code>!users</code>", text, "owner sees owner commands by default")
        self.assertIn("<code>!user [id]</code>", text)

        await self.bot._on_bang(self.upd(OWNER, "!help all"), None)
        text = CAPTURED[-1]
        self.assertIn("<code>!connect</code>", text)
        self.assertIn("<code>!users</code>", text)

    # ---------------------------------------------------------------- #
    # dispatch + args
    # ---------------------------------------------------------------- #
    async def test_bang_dispatch(self):
        await self.bot._on_bang(self.upd(OWNER, "!user 1234"), None)
        self.assertIn(font3("User 1234"), CAPTURED[-1])
        await self.bot._on_bang(self.upd(A, "!ping"), None)
        self.assertIn(font3("Pong"), CAPTURED[-1])
        await self.bot._on_bang(self.upd(A, "!id"), None)
        self.assertIn(f"<code>{A}</code>", CAPTURED[-1])
        await self.bot._on_bang(self.upd(A, "!help@SomeBot"), None)
        self.assertIn(font3("COMMANDS"), CAPTURED[-1], "@-suffixed names work")

    async def test_plain_text_commands_without_prefix_work(self):
        await self.bot._on_text(self.upd(A, "ping"), None)
        self.assertIn(font3("Pong"), CAPTURED[-1])

        await self.bot._on_text(self.upd(A, "help"), None)
        self.assertIn(font3("COMMANDS"), CAPTURED[-1])

        self.bot.tos_agreed.add(A)
        await self.bot._on_text(self.upd(A, "connect 11111111 aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa +911234567890"), None)
        self.assertEqual(self.bot.logins[A].stage, "otp")
        self.assertEqual(self.bot.logins[A].api_id, 11111111)

    async def test_plain_text_command_can_abort_login_flow(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        self.assertIn(A, self.bot.logins)
        await self.bot._on_text(self.upd(A, "cancel"), None)
        self.assertNotIn(A, self.bot.logins)
        self.assertIn(font3("Login cancelled"), CAPTURED[-1])

    async def test_cmd_args_parsing(self):
        ctx = SimpleNamespace(args=["42"])
        self.assertEqual(self.bot._cmd_args(self.upd(A, "!user 42"), ctx), ["42"])
        self.assertEqual(self.bot._cmd_args(self.upd(A, "!user 42"), None), ["42"])
        self.assertEqual(self.bot._cmd_args(self.upd(A, "!user 42 77"), None),
                         ["42", "77"])
        self.assertEqual(self.bot._cmd_args(self.upd(A, "!user"), None), [])
        self.assertEqual(self.bot._cmd_args(self.upd(A, "!connect 1 2 3"), None),
                         ["1", "2", "3"])

    async def test_unknown_bang_and_login_fallback(self):
        await self.bot._on_bang(self.upd(A, "!nope"), None)
        self.assertIn(font3("Unknown command"), CAPTURED[-1])
        # bang lines are still valid login input while a flow is active
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        await self.bot._on_bang(self.upd(A, "!777777"), None)
        self.assertEqual(self.bot.logins[A].api_id, 777777)
        self.assertEqual(self.bot.logins[A].stage, "api_hash")

    async def test_plain_numeric_login_input_not_swallowed_by_token_handler(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        await self.bot._on_text(self.upd(A, "777777"), None)
        self.assertEqual(self.bot.logins[A].api_id, 777777)
        self.assertEqual(self.bot.logins[A].stage, "api_hash")

    # ---------------------------------------------------------------- #
    # TOS gate — connect requires agreeing to Terms first
    # ---------------------------------------------------------------- #
    async def test_connect_requires_tos_agreement(self):
        await self.bot._cmd_connect(self.upd(A), None)
        self.assertIn(font3("Terms and Conditions"), CAPTURED[-1])
        self.assertNotIn(A, self.bot.logins, "flow not started before TOS")

        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "tos_no", FakeMessage())), None)
        self.assertIn(font3("cannot proceed"), CAPTURED[-1])
        self.assertNotIn(A, self.bot.tos_agreed)

        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "tos_yes", FakeMessage())), None)
        self.assertIn(A, self.bot.tos_agreed)
        self.assertIn(font3("Step 1/3"), CAPTURED[-1])

    async def test_logout_is_premium_only(self):
        await self.bot._on_bang(self.upd(A, "!logout"), None)
        self.assertIn(font3("Premium"), CAPTURED[-1])
        self.assertNotIn("Continue?", CAPTURED[-1])
        await self.bot._on_bang(self.upd(OWNER, "!logout"), None)
        self.assertIn(font3("permanently deletes your session"), CAPTURED[-1])

    async def test_help_menu_and_premium_callbacks(self):
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "help", msg)), None)
        self.assertIn(font3("How can we help you"), msg.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "premium", msg)), None)
        self.assertIn(font3("activation code"), msg.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "premium_code_no", msg)), None)
        self.assertIn(font3("Contact an administrator"), msg.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "trial_about", msg)), None)
        self.assertIn(font3("FREE TRIAL — 7 DAYS"), msg.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "help_cmds", msg)), None)
        self.assertIn("<code>!connect</code>", msg.replies[-1])

    async def test_trial_gate_blocks_connect_then_resumes(self):
        self.bot.tos_agreed.add(A)
        self.db._trial_started[A] = None   # no active plan for A
        await self.bot._on_bang(self.upd(A, "!connect"), None)
        self.assertIn(font3("NO ACTIVE PLAN"), CAPTURED[-1])
        self.assertNotIn("Step 1/3", "\n".join(CAPTURED))
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "trial_accept", msg)), None)
        self.assertIn(font3("free trial has started"), msg.replies[0].lower())
        # the connect flow resumes automatically after activation
        self.assertIn(font3("Step 1/3"), msg.replies[-1])

    # ---------------------------------------------------------------- #
    # !connect advanced prefill: !connect <api_id> <api_hash> <phone>
    # ---------------------------------------------------------------- #
    async def test_connect_prefill_jumps_to_otp(self):
        self.bot.tos_agreed.add(A)
        api_hash = "a" * 32
        await self.bot._on_bang(
            self.upd(A, f"!connect 11111111 {api_hash} +911234567890"), None)
        self.assertEqual(self.bot.logins[A].stage, "otp")
        client = FakeLoginClient.instances[-1]
        self.assertEqual(client.api_id, 11111111)
        self.assertEqual(client.api_hash, api_hash)
        self.assertEqual(client.requested_phone, "+911234567890")
        self.assertNotIn("Step 1/3", "\n".join(CAPTURED))

    async def test_connect_prefill_invalid_usage(self):
        self.bot.tos_agreed.add(A)
        await self.bot._on_bang(self.upd(A, "!connect nope nope nope"), None)
        self.assertIn(font3("Usage: ") + "`!connect", CAPTURED[-1])
        self.assertNotIn(A, self.bot.logins, "bad prefill clears the flow")

    # ---------------------------------------------------------------- #
    # masking — never leak full phone / api id
    # ---------------------------------------------------------------- #
    async def test_status_masks_secrets(self):
        self.manager.instances[A] = self.manager._mk(
            A, STATUS_ONLINE, phone="+911234567890", api_id=11111111,
            me_name="Alice", detail="")
        await self.bot._on_bang(self.upd(A, "!status"), None)
        text = CAPTURED[-1]
        self.assertIn(font3("Status: ") + "<b>" + font3("Running") + "</b>",
                          text)
        self.assertIn(mask_phone("+911234567890"), text)
        self.assertNotIn("+911234567890", text, "full phone must be masked")
        self.assertNotIn("11111111", text, "full api id must be hidden")
        self.assertIn(font3("Uptime: 2m"), text)
        self.assertIn(font3("Reconnects: 0"), text)
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "dash_settings", msg)), None)
        self.assertIn(font3("Session: ") + "<code>user_x</code>", msg.replies[-1])
        self.assertIn(font3("USER ID"), msg.replies[-1])

    # ---------------------------------------------------------------- #
    # lifecycle feedback
    # ---------------------------------------------------------------- #
    async def test_lifecycle_commands_feedback(self):
        self.manager.instances[A] = self.manager._mk(A, STATUS_ONLINE)
        await self.bot._on_bang(self.upd(A, "!startub"), None)
        self.assertIn(font3("already running"), CAPTURED[-1])
        await self.bot._on_bang(self.upd(A, "!stop"), None)
        self.assertIn(font3("Stopped"), CAPTURED[-1])
        self.assertEqual(self.manager.calls[-1], ("stop", A))
        await self.bot._on_bang(self.upd(A, "!startub"), None)
        self.assertIn(font3("Starting"), CAPTURED[-1])
        await self.bot._on_bang(self.upd(A, "!restart"), None)
        self.assertIn(font3("Restarting"), CAPTURED[-2],
                      "progress message shows before the refreshed dashboard")
        # instance is "starting" again -> stop performs a real stop
        await self.bot._on_bang(self.upd(A, "!stop"), None)
        self.assertIn(font3("Stopped (session kept)"), CAPTURED[-1])
        self.assertEqual(self.manager.instances[A].status, "stopped")
        # now it is already stopped
        await self.bot._on_bang(self.upd(A, "!stop"), None)
        self.assertIn(font3("already stopped"), CAPTURED[-1])
        # unconnected user
        await self.bot._on_bang(self.upd(OTHER, "!stop"), None)
        self.assertIn(font3("No account connected"), CAPTURED[-1])

    # ---------------------------------------------------------------- #
    # !start welcome + state-based buttons
    # ---------------------------------------------------------------- #
    async def test_start_welcome_and_quick_actions(self):
        await self.bot._cmd_start(self.upd(A), None)
        self.assertIn(font3("SUPREME HOSTING"), CAPTURED[-1])
        self.assertIn(font3("What would you like to do?"), CAPTURED[-1])
        # userbot branch (ub_host callback) shows the account status
        msg = FakeMessage()
        await self.bot._on_callback(
            SimpleNamespace(callback_query=FakeQuery(A, "ub_host", msg)), None)
        self.assertIn(font3("SUPREME USERBOT"), msg.replies[-1])
        self.assertIn(font3("Your Account Status:** Not Connected"), msg.replies[-1])
        self.manager.instances[A] = self.manager._mk(A, STATUS_ONLINE)
        msg2 = FakeMessage()
        await self.bot._on_callback(
            SimpleNamespace(callback_query=FakeQuery(A, "ub_host", msg2)), None)
        self.assertIn(font3("Your Account Status:** Connected"), msg2.replies[-1])

    async def test_quick_action_callbacks(self):
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(callback_query=FakeQuery(A, "status", msg)), None)
        self.assertIn(font3("Not connected"), msg.replies[-1])

        self.manager.instances[A] = self.manager._mk(A, STATUS_ONLINE)
        await self.bot._on_callback(SimpleNamespace(callback_query=FakeQuery(A, "stop", msg)), None)
        self.assertIn(font3("stopped"), msg.replies[-1].lower())
        self.assertEqual(self.manager.instances[A].status, "stopped")
        await self.bot._on_callback(SimpleNamespace(callback_query=FakeQuery(A, "restart", msg)), None)
        self.assertIn(font3("Restarting"), msg.replies[-1])

    # ---------------------------------------------------------------- #
    # account recognition — the connected account's own ID also works
    # ---------------------------------------------------------------- #
    async def test_account_recognized_by_its_own_id(self):
        inst = self.manager._mk(A, STATUS_ONLINE, me_name="Rose")
        inst.me_id = 8909423329
        self.manager.instances[A] = inst
        # Rose's owner messaging the bot sees the same account
        await self.bot._on_bang(self.upd(A, "!status"), None)
        self.assertIn(font3("Status: ") + "<b>" + font3("Running") + "</b>",
                          CAPTURED[-1])
        self.assertIn(font3("Rose"), CAPTURED[-1])
        # the account itself messaging the bot is recognized too
        await self.bot._on_bang(self.upd(8909423329, "!status"), None)
        self.assertIn(font3("Status: ") + "<b>" + font3("Running") + "</b>",
                          CAPTURED[-1])
        await self.bot._on_bang(self.upd(8909423329, "!stop"), None)
        self.assertEqual(self.manager.calls[-1], ("stop", A))
        await self.bot._on_bang(self.upd(8909423329, "!start"), None)
        self.assertIn(font3("SUPREME HOSTING"), CAPTURED[-1])
        msg3 = FakeMessage()
        await self.bot._on_callback(
            SimpleNamespace(callback_query=FakeQuery(8909423329, "ub_host", msg3)), None)
        self.assertIn(font3("Your Account Status:** Connected"), msg3.replies[-1])
        # unconnected user still sees Not connected
        await self.bot._on_bang(self.upd(OTHER, "!status"), None)
        self.assertIn(font3("Status: Not connected"), CAPTURED[-1])

    async def test_joined_shows_bot_starts_owner_only(self):
        # !joined counts who STARTED the bot, not who connected
        await self.bot._on_bang(self.upd(A, "!joined"), None)
        self.assertIn(font3("Owner only"), CAPTURED[-1])
        self.manager.instances[A] = self.manager._mk(A, STATUS_ONLINE, me_name="Rose")
        await self.bot._cmd_start(self.upd(A), None)
        await self.bot._cmd_start(self.upd(OTHER), None)
        await self.bot._on_bang(self.upd(OWNER, "!joined"), None)
        text = CAPTURED[-1]
        self.assertIn(font3("2 total"), text)
        self.assertIn(str(A), text)
        self.assertIn(str(OTHER), text)
        # /-style commands still work through the same handlers
        await self.bot._cmd_status(self.upd(A), SimpleNamespace(args=[]))
        self.assertIn(font3("YOUR ACCOUNT"), CAPTURED[-1])


    # ---------------------------------------------------------------- #
    # !mybots / !unhost — tenant bot hosting views + trial gating
    # ---------------------------------------------------------------- #
    async def test_mybots_requires_host_manager(self):
        await self.bot._on_bang(self.upd(A, "!mybots"), None)
        self.assertIn(font3("not available"), CAPTURED[-1])

    async def test_mybots_gated_when_no_active_plan(self):
        self.bot.host = FakeHost()
        self.db._trial_started[A] = None
        await self.bot._on_bang(self.upd(A, "!mybots"), None)
        self.assertIn(font3("NO ACTIVE PLAN"), CAPTURED[-1])
        self.assertEqual(self.bot.pending_gate.get(A), "mybots")
        self.assertNotIn("Your hosted bots", CAPTURED[-1],
                         "no plan -> no details leak")

    async def test_mybots_shows_own_bots_and_details(self):
        host = FakeHost()
        host.bots = [
            {"owner": A, "id": 111, "username": "one", "running": True,
             "token": "t1"},
            {"owner": A, "id": 222, "username": None, "running": False,
             "token": "t2"},
            {"owner": OTHER, "id": 333, "username": "other", "running": True,
             "token": "t3"},
        ]
        self.bot.host = host
        await self.bot._on_bang(self.upd(A, "!mybots"), None)
        text = CAPTURED[-1]
        self.assertIn(font3("YOUR HOSTED BOTS"), text)
        self.assertIn(font3("@one"), text)
        self.assertIn(font3("running"), text)
        self.assertIn(font3("stopped"), text)
        self.assertNotIn("@other", text, "other tenants' bots hidden")

    async def test_mybots_owner_sees_all_tenants(self):
        host = FakeHost()
        host.tenants = [A, OTHER]
        host.bots = [
            {"owner": A, "id": 111, "username": "one", "running": True,
             "token": "t1"},
            {"owner": OTHER, "id": 333, "username": "other", "running": True,
             "token": "t3"},
        ]
        self.bot.host = host
        await self.bot._on_bang(self.upd(OWNER, "!mybots"), None)
        text = CAPTURED[-1]
        self.assertIn(font3("YOUR HOSTED BOTS"), text)
        # owner-admin's mybots now shows only their own bots (not all tenants)
        # since admin_hoststatus is the dedicated all-tenants view

    async def test_unhost_requires_bot_ref(self):
        host = FakeHost()
        self.bot.host = host
        await self.bot._on_bang(self.upd(A, "!unhost"), None)
        self.assertIn("`!unhost", CAPTURED[-1])
        self.assertEqual(host.unhost_calls, [])

    async def test_unhost_passes_ref_and_admin_flag(self):
        host = FakeHost()
        self.bot.host = host
        await self.bot._on_bang(self.upd(A, "!unhost @one"), None)
        self.assertEqual(host.unhost_calls[-1][:2], (A, "@one"))
        self.assertFalse(host.unhost_calls[-1][2], "non-admin actor flag")
        self.assertIn(font3("now unhosted"), CAPTURED[-1])
        await self.bot._on_bang(self.upd(OWNER, "!unhost 333"), None)
        self.assertEqual(host.unhost_calls[-1][:2], (OWNER, "333"))
        self.assertTrue(host.unhost_calls[-1][2], "admin actor flag")

    async def test_unhost_gated_when_no_active_plan(self):
        self.db._trial_started[A] = None
        self.bot.host = FakeHost()
        await self.bot._on_bang(self.upd(A, "!unhost @one"), None)
        self.assertIn(font3("NO ACTIVE PLAN"), CAPTURED[-1])
        self.assertEqual(self.bot.pending_gate.get(A), "unhost")

    async def test_trial_accept_resumes_mybots(self):
        self.bot.host = FakeHost()
        self.db._trial_started[A] = None
        await self.bot._on_bang(self.upd(A, "!mybots"), None)
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "trial_accept", msg)), None)
        self.assertIn(font3("free trial has started"), msg.replies[0].lower())
        self.assertIn(font3("YOUR HOSTED BOTS"), msg.replies[-1])

    # ---------------------------------------------------------------- #
    # login safety — one flow per user, resend with fresh code
    # ---------------------------------------------------------------- #
    async def test_begin_login_does_not_overwrite_active_flow(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        first = self.bot.logins[A]
        await self.bot._begin_login(self.upd(A), A, A)
        self.assertIn(font3("already have a login"), CAPTURED[-1])
        self.assertIs(self.bot.logins[A], first,
                      "second connect must not replace the active flow")
        self.assertEqual(first.stage, "api_id")

    async def test_inline_connect_rejected_when_flow_active(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        update = SimpleNamespace(
            effective_message=FakeMessage(),
            chosen_inline_result=SimpleNamespace(
                from_user=SimpleNamespace(id=A),
                query="connect 11111111 " + "a" * 32 + " +911234567890"))
        await self.bot._on_chosen_inline(update, None)
        self.assertIn(font3("already have a login"), CAPTURED[-1])
        self.assertEqual(self.bot.logins[A].stage, "api_id",
                         "inline connect must not advance the DM flow")

    async def test_inline_code_rejected_outside_otp_stage(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        update = SimpleNamespace(
            effective_message=FakeMessage(),
            chosen_inline_result=SimpleNamespace(
                from_user=SimpleNamespace(id=A),
                query="code 12345"))
        await self.bot._on_chosen_inline(update, None)
        self.assertIn(font3("No code is pending"), CAPTURED[-1])

    async def test_resend_cooldown_blocks(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        flow = self.bot.logins[A]
        flow.stage = "otp"
        flow.phone = "+911234567890"
        flow.last_code_request_at = time.time()
        before = len(FakeLoginClient.code_requests)
        await self.bot._resend_code(self.upd(A), flow)
        self.assertIn(font3("Please wait"), CAPTURED[-1])
        self.assertEqual(len(FakeLoginClient.code_requests), before,
                         "cooldown must not fire a new code request")

    async def test_resend_requests_fresh_code_and_hash(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        flow = self.bot.logins[A]
        flow.stage = "otp"
        flow.phone = "+911234567890"
        flow.api_id = 11111111
        flow.api_hash = "a" * 32
        flow.client = FakeLoginClient("s", 11111111, "a" * 32)
        flow.last_code_request_at = 0.0
        await self.bot._resend_code(self.upd(A), flow)
        self.assertIn(font3("New code sent"), CAPTURED[-1])
        self.assertEqual(flow.phone_code_hash, "h1")
        self.assertEqual(len(FakeLoginClient.code_requests), 1)
        self.assertGreater(flow.last_code_request_at, 0)

    async def test_resend_callback_without_flow(self):
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "resend_code", msg)), None)
        self.assertIn(font3("No pending login"), msg.replies[-1])

    async def test_expired_code_keeps_flow_for_resend(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        flow = self.bot.logins[A]
        flow.stage = "otp"
        flow.client = FakeLoginClient("s", 11111111, "a" * 32)
        flow.client.fail_sign_in = PhoneCodeExpiredError("expired")
        u = self.upd(A)
        await self.bot._stage_otp(u, flow, "12345")
        self.assertIn(font3("expired"), CAPTURED[-1].lower())
        self.assertIn(font3("Resend"), CAPTURED[-1])
        self.assertIn(A, self.bot.logins,
                      "expired code must keep the flow alive for resend")
        self.assertIn("resend_code", self._kb_datas(u.message))
        self.assertIn("cancel_login", self._kb_datas(u.message))

    async def test_wrong_code_hints_resend(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        flow = self.bot.logins[A]
        flow.stage = "otp"
        flow.client = FakeLoginClient("s", 11111111, "a" * 32)
        flow.client.fail_sign_in = PhoneCodeInvalidError("invalid")
        await self.bot._stage_otp(self.upd(A), flow, "99999")
        self.assertIn(font3("Wrong code"), CAPTURED[-1])
        self.assertIn(A, self.bot.logins, "wrong code must not kill the flow")

    async def test_wrong_code_twice_shows_troubleshooting_tips(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        flow = self.bot.logins[A]
        flow.stage = "otp"
        flow.client = FakeLoginClient("s", 11111111, "a" * 32)
        flow.client.fail_sign_in = PhoneCodeInvalidError("invalid")
        await self.bot._stage_otp(self.upd(A), flow, "11111")
        self.assertNotIn("Troubleshooting", CAPTURED[-1],
                         "first failure is a plain retry hint")
        await self.bot._stage_otp(self.upd(A), flow, "22222")
        self.assertIn(font3("Troubleshooting"), CAPTURED[-1],
                      "second failure adds troubleshooting tips")
        self.assertEqual(flow.otp_fails, 2)

    async def test_ticket_label_handles_row_objects_and_ids(self):
        class FakeRow:
            def __getitem__(self, k):
                return {"id": 7, "created_at": "2026-08-19T10:00:00",
                        "category": "login", "message": "x",
                        "priority": "normal", "status": "open",
                        "escalated": 0, "assigned": None,
                        "user_id": A, "context": "{}",
                        "replies": "[]"}[k]

        self.assertEqual(self.bot._ticket_label(7), f"SOS-{Datetime.now():%d%m}-7")
        self.assertEqual(self.bot._ticket_label(FakeRow()), "SOS-1908-7")
        self.assertEqual(self.bot._ticket_label(
            {"id": 3, "created_at": "2026-08-19 10:00:00"}), "SOS-1908-3")

    async def test_ticket_shows_username_when_available(self):
        msg = FakeMessage()
        for data in ("support", "tcat:support:login"):
            await self.bot._on_callback(SimpleNamespace(
                callback_query=FakeQuery(A, data, msg)), None)
        u = self.upd(A, "otp problem")
        u.effective_user.username = "samar"
        u.effective_user.full_name = "Samar Singh"
        await self.bot._on_text(u, None)
        msg2 = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "mytickets", msg2)), None)
        self.assertIn(font3("YOUR SUPPORT CASES"), msg2.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "myview:1", msg2)), None)
        self.assertIn(font3("@samar"), msg2.replies[-1])
        # admin detail shows the @username too
        msg3 = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "ticket_view:1", msg3)), None)
        self.assertIn(font3("@samar"), msg3.replies[-1])
        self.assertIn(str(A), msg3.replies[-1], "user id is still visible")

    async def test_reply_auto_assigns_unassigned_ticket(self):
        app = FakeApp()
        self.bot.app = app
        msg = FakeMessage()
        for data in ("support", "tcat:support:other"):
            await self.bot._on_callback(SimpleNamespace(
                callback_query=FakeQuery(A, data, msg)), None)
        await self.bot._on_text(self.upd(A, "help me"), None)
        self.assertIsNone(self.db.get_ticket(1)["assigned"])
        msg2 = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "ticket_reply:1", msg2)), None)
        await self.bot._on_text(
            self.upd(OWNER, "dono ko milke dekhte hain"), None)
        self.assertEqual(self.db.get_ticket(1)["assigned"], OWNER,
                         "replying auto-assigns the ticket")
        self.assertIn(font3("Auto-assigned"), CAPTURED[-1])

    async def test_canned_reply_sends_and_auto_assigns(self):
        app = FakeApp()
        self.bot.app = app
        msg = FakeMessage()
        for data in ("support", "tcat:support:login"):
            await self.bot._on_callback(SimpleNamespace(
                callback_query=FakeQuery(A, data, msg)), None)
        await self.bot._on_text(self.upd(A, "stuck on otp"), None)
        msg2 = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "canned:1", msg2)), None)
        self.assertIn(font3("Quick replies"), msg2.replies[-1])
        datas = [b.callback_data for row in
                 msg2.last_kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertIn("canned_pick:1:0", datas)
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "canned_pick:1:0", msg2)), None)
        self.assertIn(font3("Resend code"), app.bot.sent[-1][1],
                      "canned reply delivered to the user")
        self.assertEqual(self.db.get_ticket(1)["assigned"], OWNER,
                         "canned reply auto-assigns too")
        self.assertIn("Resend code", self.db.get_ticket(1)["replies"])

    async def test_tickets_sorted_priority_first(self):
        for i in range(1, 5):
            self.db.create_ticket(1300 + i, "ask", "other", "normal",
                                  f"normal {i}", {})
        self.db._tickets[1]["priority"] = "urgent"
        await self.bot._cmd_tickets(self.upd(OWNER), None)
        text = CAPTURED[-1]
        self.assertLess(text.find(LBL(1)), text.find(LBL(2)),
                        "urgent ticket listed before normal ones")

    # ---------------------------------------------------------------- #
    # wizard editing — one message edited through all login steps
    # ---------------------------------------------------------------- #
    async def test_wizard_message_edited_in_place(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        self.assertIn(A, self.bot._wizard, "wizard message recorded")
        app = FakeApp()
        self.bot.app = app
        flow = self.bot.logins[A]
        n = len(CAPTURED)
        await self.bot._stage_api_id(self.upd(A, "777777"), flow, "777777")
        self.assertEqual(len(app.bot.edited), 1,
                         "step 2/3 edits the wizard instead of a new reply")
        self.assertIn(font3("Step 2/3"), app.bot.edited[0][0])
        self.assertEqual(len(CAPTURED), n, "no extra reply message posted")

    async def test_cancel_edits_wizard_message(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        app = FakeApp()
        self.bot.app = app
        n = len(CAPTURED)
        await self.bot._cmd_cancel(self.upd(A), None)
        self.assertNotIn(A, self.bot.logins, "cancel always clears the flow")
        self.assertIn(font3("Login cancelled"), app.bot.edited[0][0])
        self.assertEqual(len(CAPTURED), n, "cancel edits wizard, no new msg")

    # ---------------------------------------------------------------- #
    # support tickets — form, priorities, admin inbox, SLA escalation
    # ---------------------------------------------------------------- #
    async def test_contact_support_creates_urgent_ticket(self):
        app = FakeApp()
        self.bot.app = app
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "support", msg)), None)
        self.assertIn(font3("CONTACT SUPPORT"), msg.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "tcat:support:login", msg)), None)
        self.assertEqual(self.bot.ticket_pick.get(A), ("support", "login"))
        u = self.upd(A, "otp code hi nahi aya")
        await self.bot._on_text(u, None)
        self.assertIn(font3(f"Support Case {LBL(1)} created"), CAPTURED[-1])
        self.assertIn(font3("urgent"), CAPTURED[-1])
        self.assertNotIn(A, self.bot.ticket_pick, "pick cleared after create")
        t = self.db.get_ticket(1)
        self.assertEqual(t["priority"], "urgent", "contact support = urgent")
        self.assertEqual(t["kind"], "support")
        self.assertIn(LBL(1), app.bot.sent[0][1],
                      "owners got the new-ticket notification")
        kb = u.message.last_kwargs.get("reply_markup")
        self.assertIsNotNone(kb, "ack has inline buttons")
        datas = [b.callback_data for row in kb.inline_keyboard
                 for b in row]
        self.assertIn("mytickets", datas, "ack has View my ticket button")
        self.assertIn("home", datas, "ack has Home button")

    async def test_open_ticket_dedupes_new_tickets(self):
        app = FakeApp()
        self.bot.app = app
        msg = FakeMessage()
        for data in ("support", "tcat:support:other"):
            await self.bot._on_callback(SimpleNamespace(
                callback_query=FakeQuery(A, data, msg)), None)
        await self.bot._on_text(self.upd(A, "first issue"), None)
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "tcat:support:other", msg)), None)
        await self.bot._on_text(self.upd(A, "second issue"), None)
        self.assertEqual(len(self.db.open_tickets()), 1,
                         "one open ticket per user")
        self.assertIn(font3("already have an open support case"), CAPTURED[-1])

    async def test_ask_flow_faq_then_normal_ticket(self):
        app = FakeApp()
        self.bot.app = app
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "ask", msg)), None)
        self.assertIn(font3("Ask a question"), msg.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "ask_more", msg)), None)
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "tcat:ask:bot", msg)), None)
        self.assertEqual(self.bot.ticket_pick.get(A), ("ask", "bot"))
        await self.bot._on_text(self.upd(A, "mera bot band kyu hua?"), None)
        t = self.db.get_ticket(1)
        self.assertEqual(t["priority"], "normal", "ask = normal priority")
        self.assertIn(LBL(1), app.bot.sent[0][1])

    async def test_smart_faq_tip_skips_ticket(self):
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "tcat:ask:login", msg)), None)
        await self.bot._on_text(
            self.upd(A, "code expiry ho gya resend nahi ho raha"), None)
        self.assertIn(font3("Codes expire"), CAPTURED[-1])
        self.assertEqual(self.db.open_tickets(), [],
                         "faq tip answers without opening a ticket")

    async def test_ticket_context_captures_login_stage(self):
        msg = FakeMessage()
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        self.bot.logins[A].stage = "otp"
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "tcat:support:login", msg)), None)
        await self.bot._on_text(self.upd(A, "code nahi mila"), None)
        t = self.db.get_ticket(1)
        self.assertIn("otp", t["context"], "ticket carries flow stage")

    async def test_admin_tickets_summary_and_detail(self):
        app = FakeApp()
        self.bot.app = app
        msg = FakeMessage()
        for data in ("support", "tcat:support:billing"):
            await self.bot._on_callback(SimpleNamespace(
                callback_query=FakeQuery(A, data, msg)), None)
        await self.bot._on_text(self.upd(A, "premium nahi mila"), None)
        await self.bot._cmd_tickets(self.upd(OWNER), None)
        self.assertIn(LBL(1), CAPTURED[-1])
        self.assertIn(font3("Billing / Premium"), CAPTURED[-1])
        await self.bot._cmd_ticket(self.upd(OWNER, "/ticket 1"), None)
        self.assertIn(font3(f"SUPPORT CASE {LBL(1)}"), CAPTURED[-1])
        self.assertIn(font3("premium nahi mila"), CAPTURED[-1])

    async def test_tickets_pagination(self):
        for i in range(1, 11):
            self.db.create_ticket(1000 + i, "ask", "other", "normal",
                                  f"issue number {i}", {})
        self.db._tickets[2]["priority"] = "urgent"
        await self.bot._cmd_tickets(self.upd(OWNER), None)
        last = CAPTURED[-1]
        self.assertIn(font3("page 1/2"), last)
        self.assertIn(LBL(1), last)
        self.assertNotIn(LBL(9), last, "page 1 shows only 8 tickets")
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "tlist::2", msg)), None)
        self.assertIn(font3("page 2/2"), msg.replies[-1])
        self.assertIn(LBL(9), msg.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "tlist::99", msg)), None)
        self.assertIn(font3("page 2/2"), msg.replies[-1],
                      "page beyond last clamps to the last page")

    async def test_tickets_filters(self):
        for i in range(1, 5):
            self.db.create_ticket(1100 + i, "ask", "other", "normal",
                                  f"normal issue {i}", {})
        self.db._tickets[1]["priority"] = "urgent"
        self.db._tickets[2]["priority"] = "urgent"
        self.db._tickets[3]["assigned"] = OWNER
        await self.bot._cmd_tickets(self.upd(OWNER, "/tickets urgent"),
                                    None)
        last = CAPTURED[-1]
        self.assertIn("Open: 2", last)
        self.assertIn(font3("urgent"), last)
        self.assertNotIn(LBL(4), last)
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "tlist:unassigned:1", msg)),
            None)
        self.assertIn(font3("unassigned"), msg.replies[-1])
        self.assertIn(LBL(4), msg.replies[-1])
        self.assertNotIn(LBL(3), msg.replies[-1],
                         "assigned ticket hidden in unassigned filter")
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "tlist:mine:1", msg)), None)
        self.assertIn(LBL(3), msg.replies[-1])
        self.assertIn("Open: 1", msg.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "tlist::1", msg)), None)
        self.assertIn("Open: 4", msg.replies[-1])
        self.assertIn("🔴 Urgent: 2", msg.replies[-1],
                      "header shows urgent count")

    async def test_ticket_list_edited_in_place(self):
        app = FakeApp()
        self.bot.app = app
        for i in range(1, 10):
            self.db.create_ticket(1200 + i, "ask", "other", "normal",
                                  f"issue {i}", {})
        await self.bot._cmd_tickets(self.upd(OWNER), None)
        self.assertIn(OWNER, self.bot._tlist_msgs, "list message tracked")
        msg = FakeMessage()
        n = len(CAPTURED)
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "tlist::2", msg)), None)
        self.assertGreaterEqual(len(app.bot.edited), 1,
                                "next page edits the list in place")
        self.assertEqual(len(CAPTURED), n, "no new message on paging")

    async def test_ticket_view_from_list(self):
        self.db.create_ticket(A, "support", "login", "urgent",
                              "code nahi aya", {"flow_stage": "otp"})
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "ticket_view:1", msg)), None)
        self.assertIn(font3(f"SUPPORT CASE {LBL(1)}"), msg.replies[-1])
        self.assertIn(font3("code nahi aya"), msg.replies[-1])

    async def test_admin_ticket_reply_flow(self):
        app = FakeApp()
        self.bot.app = app
        msg = FakeMessage()
        for data in ("support", "tcat:support:login"):
            await self.bot._on_callback(SimpleNamespace(
                callback_query=FakeQuery(A, data, msg)), None)
        await self.bot._on_text(self.upd(A, "otp problem"), None)
        msg2 = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "ticket_reply:1", msg2)), None)
        self.assertEqual(self.bot.ticket_reply.get(OWNER), 1)
        await self.bot._on_text(
            self.upd(OWNER, "resend button dabao aur naya code use karo"),
            None)
        self.assertIn(font3("Reply sent"), CAPTURED[-1])
        self.assertNotIn(OWNER, self.bot.ticket_reply)
        self.assertIn((A, self.bot._fancy_text(
                        "📨 **Reply from SUPREME Support** — Support Case "
                        f"`{LBL(1)}`\n\nresend button dabao aur naya code "
                        "use karo")), app.bot.sent)
        t = self.db.get_ticket(1)
        self.assertIn("resend button", t["replies"],
                      "reply appended to the ticket record")

    async def test_user_views_and_replies_to_own_ticket(self):
        app = FakeApp()
        self.bot.app = app
        msg = FakeMessage()
        for data in ("support", "tcat:support:login"):
            await self.bot._on_callback(SimpleNamespace(
                callback_query=FakeQuery(A, data, msg)), None)
        await self.bot._on_text(self.upd(A, "otp problem"), None)
        msg2 = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "mytickets", msg2)), None)
        self.assertIn(font3("YOUR SUPPORT CASES"), msg2.replies[-1])
        self.assertIn(LBL(1), msg2.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "myview:1", msg2)), None)
        self.assertIn(font3("SUPPORT CASE"), msg2.replies[-1])
        self.assertIn(font3("@otp problem"), msg2.replies[-1],
                      "case message shown with @ prefix")
        n_sent = len(app.bot.sent)
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "myreply:1", msg2)), None)
        self.assertEqual(self.bot.user_ticket_reply.get(A), 1)
        await self.bot._on_text(self.upd(A, "haan abhi bhi issue hai"), None)
        self.assertIn(font3("Reply added"), CAPTURED[-1])
        self.assertNotIn(A, self.bot.user_ticket_reply)
        self.assertIn("haan abhi", self.db.get_ticket(1)["replies"])
        self.assertGreater(len(app.bot.sent), n_sent,
                           "owners got the user-reply notification")
        self.assertIn(LBL(1), app.bot.sent[-1][1])
        # other users cannot reply on someone else's ticket
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OTHER, "myreply:1", msg2)), None)
        self.assertIn(font3("not yours"), msg2.replies[-1])

    async def test_dashboard_actions_and_not_connected(self):
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OTHER, "dash_stop", msg)), None)
        self.assertIn(font3("Not connected"), msg.replies[-1])
        self.manager.instances[A] = self.manager._mk(A, STATUS_ONLINE)
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "dash_stop", msg)), None)
        self.assertEqual(self.manager.calls[-1], ("stop", A))
        self.manager.instances[A] = self.manager._mk(A, "stopped")
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "dash_restart", msg)), None)
        self.assertEqual(self.manager.calls[-1], ("restart", A))
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "dash_stats", msg)), None)
        self.assertIn(font3("STATISTICS"), msg.replies[-1])
        self.assertIn(font3("Reconnects: 0"), msg.replies[-1])

    async def test_admin_ticket_assign_close_escalate(self):
        app = FakeApp()
        self.bot.app = app
        msg = FakeMessage()
        for data in ("support", "tcat:support:other"):
            await self.bot._on_callback(SimpleNamespace(
                callback_query=FakeQuery(A, data, msg)), None)
        await self.bot._on_text(self.upd(A, "help me"), None)
        msg2 = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "ticket_assign:1", msg2)), None)
        self.assertEqual(self.db.get_ticket(1)["assigned"], OWNER)
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "ticket_esc:1", msg2)), None)
        t = self.db.get_ticket(1)
        self.assertEqual(t["priority"], "urgent")
        self.assertEqual(t["escalated"], 1)
        self.assertIn(font3("Escalated"), app.bot.sent[-1][1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "ticket_close:1", msg2)), None)
        self.assertEqual(self.db.get_ticket(1)["status"], "closed")
        self.assertIn(font3("was closed"), app.bot.sent[-1][1],
                      "user got the closure notice")

    async def test_ticket_admin_only(self):
        msg = FakeMessage()
        await self.bot._cmd_tickets(self.upd(A), None)
        self.assertIn(font3("Owner only"), CAPTURED[-1])
        await self.bot._cmd_ticket(self.upd(A, "/ticket 1"), None)
        self.assertIn(font3("Owner only"), CAPTURED[-1])
        for data in ("ticket_reply:1", "ticket_assign:1",
                     "ticket_close:1", "ticket_esc:1"):
            await self.bot._on_callback(SimpleNamespace(
                callback_query=FakeQuery(A, data, msg)), None)
            self.assertIn(font3("Owner only"), msg.replies[-1])

    async def test_escalation_flags_and_notifies(self):
        app = FakeApp()
        self.bot.app = app
        msg = FakeMessage()
        for data in ("support", "tcat:support:login"):
            await self.bot._on_callback(SimpleNamespace(
                callback_query=FakeQuery(A, data, msg)), None)
        await self.bot._on_text(self.upd(A, "stuck"), None)
        await self.bot._escalate_once()
        t = self.db.get_ticket(1)
        self.assertEqual(t["escalated"], 1)
        self.assertIn(font3("SLA escalation"), app.bot.sent[-1][1])
        self.assertIn(LBL(1), app.bot.sent[-1][1])

    # ---------------------------------------------------------------- #
    # inline buttons: 2-generation cleanup + back navigation
    # ---------------------------------------------------------------- #
    def _kb_datas(self, msg):
        kb = msg.last_kwargs.get("reply_markup")
        if kb is None:
            return []
        return [b.callback_data for row in kb.inline_keyboard
                for b in row if b.callback_data]

    async def test_button_tracking_keeps_two_generations(self):
        app = FakeApp()
        self.bot.app = app
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("x", callback_data="home")]])
        for i in range(3):
            await self.bot._reply(self.upd(A, f"m{i}"), f"msg {i}",
                                  reply_markup=kb)
            await asyncio.sleep(0.01)
        queue = self.bot._button_msgs.get(A, [])
        self.assertEqual(len(queue), 2,
                         "last two button messages stay tracked")
        self.assertEqual(len(app.bot.stripped), 1,
                         "oldest stripped only once 2 newer exist")
        self.assertEqual(app.bot.stripped[0], (123, 5))
        # plain messages never strip buttons
        await self.bot._reply(self.upd(A, "plain"), "plain text")
        await asyncio.sleep(0.01)
        self.assertEqual(len(app.bot.stripped), 1,
                         "plain messages must not remove buttons")

    async def test_premium_no_code_opens_urgent_support_ticket(self):
        app = FakeApp()
        self.bot.app = app
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "premium_code_no", msg)), None)
        self.assertIn(font3("Contact Support"), msg.replies[-1])
        self.assertIn("support", self._kb_datas(msg),
                      "premium screen has Contact Support button")
        self.assertIn("premium", self._kb_datas(msg), "back button present")
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "support", msg)), None)
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "tcat:support:billing", msg)), None)
        await self.bot._on_text(self.upd(A, "premium lena hai"), None)
        t = self.db.get_ticket(1)
        self.assertEqual(t["priority"], "urgent")
        self.assertEqual(t["category"], "billing")
        self.assertIn("premium lena hai", t["message"])
        self.assertIn(LBL(1), app.bot.sent[0][1])

    async def test_faq_and_categories_have_back_buttons(self):
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "help_api_id", msg)), None)
        self.assertIn("ask", self._kb_datas(msg),
                      "help page's back button returns to the FAQ menu")
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "ask", msg)), None)
        self.assertIn("home", self._kb_datas(msg),
                      "FAQ menu can exit to home")
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "ask_more", msg)), None)
        self.assertIn("ask", self._kb_datas(msg),
                      "ask categories go back to FAQ menu")
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "support", msg)), None)
        self.assertIn("home", self._kb_datas(msg),
                      "support categories go back to home")

    async def test_support_cases_command_refuses_without_cases(self):
        await self.bot._on_bang(self.upd(A, "!support-cases"), None)
        self.assertIn(font3("haven't opened any support case"), CAPTURED[-1])
        await self.bot._on_bang(self.upd(A, "!cases"), None)
        self.assertIn(font3("haven't opened any support case"), CAPTURED[-1])

    async def test_support_cases_command_lists_after_first_case(self):
        msg = FakeMessage()
        for data in ("support", "tcat:support:login"):
            await self.bot._on_callback(SimpleNamespace(
                callback_query=FakeQuery(A, data, msg)), None)
        await self.bot._on_text(self.upd(A, "case command test"), None)
        await self.bot._on_bang(self.upd(A, "!support-cases"), None)
        self.assertIn(font3("YOUR SUPPORT CASES"), CAPTURED[-1])
        self.assertIn(LBL(1), CAPTURED[-1])

    async def test_ask_command_shows_ask_menu(self):
        await self.bot._on_bang(self.upd(A, "!ask"), None)
        self.assertIn(font3("Ask a question"), CAPTURED[-1])

    async def test_credentials_are_deleted_instantly(self):
        app = FakeApp()
        self.bot.app = app
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        for text in ("777777", "b" * 32, "+911234567890"):
            u = self.upd(A, text)
            await self.bot._on_text(u, None)
            self.assertIn((u.message.chat_id, u.message.message_id),
                          app.bot.deleted,
                          f"credential message deleted: {text}")
        self.assertEqual(self.bot.logins[A].stage, "otp")
        # wrong OTP leaves no trace in chat history
        FakeLoginClient.instances[-1].fail_sign_in = PhoneCodeInvalidError("invalid")
        u = self.upd(A, "99999")
        await self.bot._on_text(u, None)
        self.assertIn((u.message.chat_id, u.message.message_id),
                      app.bot.deleted, "wrong OTP message deleted")
        self.assertIn(font3("Wrong code"), CAPTURED[-1])

    async def test_credentials_deleted_in_prefill_connect(self):
        app = FakeApp()
        self.bot.app = app
        self.bot.tos_agreed.add(A)
        u = self.upd(A, "!connect 777777 "
                        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa +911234567890")
        await self.bot._on_bang(u, None)
        self.assertIn((u.message.chat_id, u.message.message_id),
                      app.bot.deleted,
                      "prefill command message deleted (it holds all 3)")

    async def test_owner_user_overview_and_actions(self):
        app = FakeApp()
        self.bot.app = app
        self.db.record_start(A)
        self.db.record_start(OTHER)
        await self.bot._on_bang(self.upd(OWNER, "!users"), None)
        self.assertIn(font3("OWNER DASHBOARD"), CAPTURED[-1])
        self.assertIn(str(A), CAPTURED[-1])
        self.assertIn(str(OTHER), CAPTURED[-1])
        self.assertNotIn("Total accounts", CAPTURED[-1],
                         "!users lists platform users, not just userbots")
        await self.bot._on_bang(self.upd(OWNER, "!joined"), None)
        self.assertIn(font3("Joined Users"), CAPTURED[-1])
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uview:{A}", msg)), None)
        self.assertIn(font3(f"User {A}"), msg.replies[-1])
        self.assertIn(font3("Premium:"), msg.replies[-1])
        self.assertIn(font3("Support cases: 0 (0 open)"), msg.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"upgrant:{A}", msg)), None)
        self.assertIn(font3("Premium granted"), msg.replies[-1])
        self.assertTrue(self.db.is_premium(A))
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uprevoke:{A}", msg)), None)
        self.assertIn(font3("Premium revoked"), msg.replies[-1])
        self.assertFalse(self.db.is_premium(A))
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uban:{A}", msg)), None)
        self.assertIn(font3("User banned"), msg.replies[-1])
        self.assertTrue(self.db.is_restricted(A))
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uban:{A}", msg)), None)
        self.assertIn(font3("User unbanned"), msg.replies[-1])
        self.assertFalse(self.db.is_restricted(A))
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OTHER, f"uview:{A}", msg)), None)
        self.assertIn(font3("Owner only"), msg.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uban:{OWNER}", msg)), None)
        self.assertIn(font3("Cannot ban"), msg.replies[-1])

    async def test_usernames_captured_and_shown(self):
        self.db.record_start(A)
        u = self.upd(A, "hello")
        u.effective_user.username = "samar"
        u.effective_user.full_name = "Samar Singh"
        await self.bot._on_text(u, None)
        await self.bot._on_bang(self.upd(OWNER, "!users"), None)
        self.assertIn(font3("@samar"), CAPTURED[-1])
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uview:{A}", msg)), None)
        self.assertIn(font3("@samar"), msg.replies[-1])
        self.assertIn(font3("Samar Singh"), msg.replies[-1])
        self.assertIn("udash:1", [b.callback_data
                                  for row in msg.last_kwargs[
                                      "reply_markup"].inline_keyboard
                                  for b in row],
                      "card has back-to-dashboard button")

    async def test_users_dashboard_paginates_and_opens_card(self):
        app = FakeApp()
        self.bot.app = app
        for i in range(20):
            self.db.record_start(9000 + i)
        msg = FakeMessage()
        await self.bot._on_bang(self.upd(OWNER, "!users"), None)
        self.assertIn(font3("page 1/3"), CAPTURED[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "udash:2", msg)), None)
        self.assertIn(font3("page 2/3"), app.bot.edited[-1][0])
        self.assertIn("udash:3", self._kb_datas(msg) or
                      [b.callback_data for row in
                       app.bot.edited[-1][1]["reply_markup"].inline_keyboard
                       for b in row])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "uview:9005", msg)), None)
        self.assertIn(font3("User 9005"), msg.replies[-1])
        self.assertIn("udash:2", [b.callback_data
                                  for row in msg.last_kwargs[
                                      "reply_markup"].inline_keyboard
                                  for b in row],
                      "back button returns to the dashboard page")

    async def test_2fa_password_saved_and_shown_in_credentials(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        flow = self.bot.logins[A]
        flow.stage = "2fa"
        flow.client = FakeLoginClient("s", 11111111, "a" * 32)
        flow.client.fail_sign_in = None
        await self.bot._stage_2fa(self.upd(A), flow, "mysecret")
        row = self.db.get_account(1)
        self.assertIsNotNone(row, "2FA login must persist an account")
        self.assertEqual(row["twofa"], "mysecret",
                         "correct 2FA password must be saved to DB")
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, "ucreds:1", msg)), None)
        self.assertIn("mysecret", msg.replies[-1],
                      "credentials view must show the saved 2FA password")

    async def test_spaced_otp_is_normalized(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        flow = self.bot.logins[A]
        flow.stage = "otp"
        flow.client = FakeLoginClient("s", 11111111, "a" * 32)
        calls = []
        orig = flow.client.sign_in
        async def spy(**kwargs):
            calls.append(kwargs.get("code"))
            return SimpleNamespace(ok=True)
        flow.client.sign_in = spy
        await self.bot._stage_otp(self.upd(A), flow, "1 2 3 4 5 6")
        self.assertEqual(calls, ["123456"],
                         "spaced code normalized before sign_in")
        self.assertNotIn(A, self.bot.logins,
                         "spaced OTP login completes the flow")

    async def test_wrong_code_mentions_spaced_format(self):
        self.bot.tos_agreed.add(A)
        await self.bot._cmd_connect(self.upd(A), None)
        flow = self.bot.logins[A]
        flow.stage = "otp"
        flow.client = FakeLoginClient("s", 11111111, "a" * 32)
        flow.client.fail_sign_in = PhoneCodeInvalidError("invalid")
        await self.bot._stage_otp(self.upd(A), flow, "12345")
        self.assertIn(font3("Wrong code"), CAPTURED[-1])
        self.assertIn(font3("1 2 3 4 5 6"), CAPTURED[-1],
                      "wrong-code hint shows the spaced format")

    async def test_unknown_command_relays_to_userbot(self):
        inst = self.manager._mk(A, "online")
        self.manager.instances[A] = inst
        await self.bot._on_bang(self.upd(A, "!lock all"), None)
        self.assertEqual(inst.client.sent[-1][0], A,
                         "command relayed into the same chat")
        self.assertEqual(inst.client.sent[-1][1], "!lock all")
        self.assertEqual(CAPTURED, [],
                         "relayed command must not reply as unknown")
        await asyncio.sleep(0.1)
        self.assertFalse(inst.client.deleted,
                         "cleanup deletes the relayed copy later (not instantly)")

    async def test_unknown_command_without_userbot_stays_unknown(self):
        await self.bot._on_bang(self.upd(A, "!lock all"), None)
        self.assertIn(font3("Unknown command"), CAPTURED[-1])

    async def test_slash_command_relays_to_userbot(self):
        inst = self.manager._mk(A, "online")
        self.manager.instances[A] = inst
        u = self.upd(A, "/lock all")
        u.message.text = "/lock all"
        await self.bot._on_text(u, None)
        self.assertEqual(inst.client.sent[-1][1], "/lock all")

    async def test_help_menu_has_contact_support(self):
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "help", msg)), None)
        self.assertIn("ask", self._kb_datas(msg))
        self.assertNotIn("support", self._kb_datas(msg),
                         "Contact Support stays in the premium flow only")
        self.assertNotIn("mytickets", self._kb_datas(msg),
                         "no My Tickets button before the first ticket")
        for data in ("support", "tcat:support:login"):
            await self.bot._on_callback(SimpleNamespace(
                callback_query=FakeQuery(A, data, msg)), None)
        await self.bot._on_text(self.upd(A, "pehla issue"), None)
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "help", msg)), None)
        self.assertIn("mytickets", self._kb_datas(msg),
                      "My Tickets button appears after the first ticket")
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "mytickets", msg)), None)
        self.assertIn(font3("YOUR SUPPORT CASES"), msg.replies[-1],
                      "help -> My Tickets lists the cases")
        self.assertIn("SOS-", msg.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "myview:1", msg)), None)
        self.assertIn(font3("SUPPORT CASE SOS-"), msg.replies[-1])
        self.assertIn(font3("@pehla issue"), msg.replies[-1],
                      "case message shown with @ prefix")

    # ---------------------------------------------------------------- #
    # clone reachable via /, ! and plain text
    # ---------------------------------------------------------------- #
    async def test_clone_via_bang_and_plain_text(self):
        token = "123456789:AA" + "a" * 33
        await self.bot._on_bang(self.upd(A, "!clone " + token), None)
        self.assertIn(font3("not available"), CAPTURED[-1])
        await self.bot._on_text(self.upd(A, "clone " + token), None)
        self.assertIn(font3("not available"), CAPTURED[-1])

    # ---------------------------------------------------------------- #
    # account-action notifications + ban appeal
    # ---------------------------------------------------------------- #
    async def test_ban_notifies_user_with_appeal_button(self):
        app = FakeApp()
        self.bot.app = app
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uban:{A}", msg)), None)
        self.assertIn(font3("User banned"), msg.replies[-1])
        self.assertTrue(self.db.is_restricted(A))
        self.assertEqual(app.bot.sent[-1][0], A, "banned user gets a DM")
        self.assertIn(font3("banned"), app.bot.sent[-1][1])
        self.assertIn(font3("Action by admin"), app.bot.sent[-1][1])
        kb = app.bot.sent_kwargs[-1].get("reply_markup")
        self.assertIsNotNone(kb, "ban DM carries a reply markup")
        self.assertTrue(any(
            b.callback_data == "appeal"
            for row in kb.inline_keyboard for b in row),
            "ban DM has an ⚖️ Appeal ban button")

    async def test_unban_notifies_user(self):
        app = FakeApp()
        self.bot.app = app
        self.db.set_restricted(A, True)
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uban:{A}", msg)), None)
        self.assertIn(font3("User unbanned"), msg.replies[-1])
        self.assertFalse(self.db.is_restricted(A))
        self.assertEqual(app.bot.sent[-1][0], A)
        self.assertIn(font3("Ban lifted"), app.bot.sent[-1][1])

    async def test_premium_grant_and_revoke_notify_user(self):
        app = FakeApp()
        self.bot.app = app
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"upgrant:{A}", msg)), None)
        self.assertIn(font3("Premium granted"), msg.replies[-1])
        self.assertTrue(self.db.is_premium(A))
        self.assertEqual(app.bot.sent[-1][0], A)
        self.assertIn(font3("Premium activated"), app.bot.sent[-1][1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uprevoke:{A}", msg)), None)
        self.assertIn(font3("Premium revoked"), msg.replies[-1])
        self.assertFalse(self.db.is_premium(A))
        self.assertEqual(app.bot.sent[-1][0], A)
        self.assertIn(font3("Premium removed"), app.bot.sent[-1][1])

    async def test_appeal_flow_creates_appeal_ticket_urgent(self):
        self.db.set_restricted(A, True)
        self.db.record_start(A)
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "appeal", msg)), None)
        self.assertIn(font3("Ban Appeal"), msg.replies[-1])
        await self.bot._on_text(self.upd(A, "I never broke any rule"), None)
        t = self.db.get_ticket(1)
        self.assertIsNotNone(t)
        self.assertEqual(t["kind"], "appeal")
        self.assertEqual(t["category"], "appeal")
        self.assertEqual(t["priority"], "urgent")
        self.assertEqual(t["message"], "I never broke any rule")
        self.assertIn(font3("Appeal submitted"), CAPTURED[-1])

    async def test_appeal_flow_blocked_when_open_appeal_exists(self):
        self.db.set_restricted(A, True)
        self.db.create_ticket(A, "appeal", "appeal", "urgent", "first appeal", {})
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "appeal", msg)), None)
        self.assertIn(font3("already under review"), msg.replies[-1])

    async def test_appeal_callback_when_not_banned(self):
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "appeal", msg)), None)
        self.assertIn(font3("not banned"), msg.replies[-1])

    async def test_cmd_start_banned_shows_appeal_button(self):
        self.db.set_restricted(A, True)
        u = self.upd(A)
        await self.bot._cmd_start(u, None)
        self.assertIn(font3("banned"), CAPTURED[-1])
        self.assertTrue(any(
            b.callback_data == "appeal"
            for row in u.message.last_kwargs[
                "reply_markup"].inline_keyboard
            for b in row),
            "/start for a banned user offers the ⚖️ Appeal ban button")

    # ---------------------------------------------------------------- #
    # admin user-card controls: ban stops everything, uub/ubstop/
    # ubstart/ulock stop+start userbots & hosted bots and lock owners out
    # ---------------------------------------------------------------- #
    def _flat_kb(self, kb):
        return [(b.text, b.callback_data,
                 getattr(b, "style", None) or None)
                for row in kb.inline_keyboard for b in row]

    def _card_datas(self, msg):
        return [b.callback_data
                for row in msg.last_kwargs["reply_markup"].inline_keyboard
                for b in row]

    async def test_ban_stops_userbot_and_hosted_bots(self):
        self.manager.instances[A] = self.manager._mk(A, STATUS_ONLINE)
        host = FakeHost()
        host.bots = [
            {"owner": A, "id": 111, "username": "one", "running": True,
             "token": "t1"},
            {"owner": A, "id": 222, "username": "two", "running": False,
             "token": "t2"},
        ]
        self.bot.host = host
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uban:{A}", msg)), None)
        self.assertIn(font3("User banned"), msg.replies[-1])
        self.assertTrue(self.db.is_restricted(A))
        self.assertEqual(
            self.manager.instances[A].status, "stopped",
            "banning must actually stop the user's userbot")
        self.assertFalse(host.bots[0]["running"],
                         "banning must stop the user's running hosted bots")
        self.assertFalse(host.bots[1]["running"])

    async def test_admin_stop_userbot_locks_owner_out(self):
        self.manager.instances[A] = self.manager._mk(A, STATUS_ONLINE)
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uub:{A}", msg)), None)
        self.assertIn(font3("controls locked"), msg.replies[-1])
        self.assertEqual(self.manager.instances[A].status, "stopped")
        self.assertTrue(self.bot._admin_locked(A), "admin stop sets the lock")
        # banned-owner path: the locked owner cannot start it back
        await self.bot._on_bang(self.upd(A, "!startub"), None)
        self.assertIn(font3("locked your controls"), CAPTURED[-1])
        self.assertEqual(self.manager.instances[A].status, "stopped",
                         "owner must not restart a userbot the admin stopped")

    async def test_admin_start_userbot_unlocks_owner(self):
        self.manager.instances[A] = self.manager._mk(A, "stopped")
        self.db.save_settings(A, {"admin_locked": True})
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uub:{A}", msg)), None)
        self.assertIn(font3("controls unlocked"), msg.replies[-1])
        self.assertEqual(self.manager.instances[A].status, "starting")
        self.assertFalse(self.bot._admin_locked(A), "admin start clears the lock")
        # owner's own start works again
        await self.bot._on_bang(self.upd(A, "!startub"), None)
        self.assertNotIn(font3("locked your controls"), CAPTURED[-1])

    async def test_admin_bot_controls_lock_and_unlock(self):
        host = FakeHost()
        host.bots = [
            {"owner": A, "id": 111, "username": "one", "running": True,
             "token": "t1"},
            {"owner": A, "id": 222, "username": None, "running": False,
             "token": "t2"},
        ]
        self.bot.host = host
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"ubstop:{A}", msg)), None)
        self.assertIn(font3("1 hosted bot(s) stopped"), msg.replies[-1])
        self.assertFalse(host.bots[0]["running"])
        self.assertFalse(host.bots[1]["running"])
        self.assertTrue(self.bot._admin_locked(A), "admin bot-stop locks controls")
        # locked owner cannot manage their bots from the mybots panel
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "mng_act:start:one", msg)), None)
        self.assertIn(font3("locked your bot controls"), msg.replies[-1])
        self.assertFalse(host.bots[0]["running"], "locked owner cannot start their bot")
        # admin can still act
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"ubstart:{A}", msg)), None)
        self.assertIn(font3("2 hosted bot(s) started"), msg.replies[-1])
        self.assertTrue(host.bots[0]["running"])
        self.assertTrue(host.bots[1]["running"])
        self.assertFalse(self.bot._admin_locked(A), "admin start clears the lock")

    async def test_admin_lock_toggle_pure_restriction(self):
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"ulock:{A}", msg)), None)
        self.assertTrue(self.bot._admin_locked(A))
        self.assertIn(font3("locked — owner cannot start/stop"), msg.replies[-1])
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"ulock:{A}", msg)), None)
        self.assertFalse(self.bot._admin_locked(A))
        self.assertIn(font3("Controls unlocked"), msg.replies[-1])

    async def test_bot_controls_buttons_only_for_admins(self):
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OTHER, f"uub:{A}", msg)), None)
        self.assertIn(font3("Owner only"), msg.replies[-1])

    async def test_user_card_has_color_coded_control_buttons(self):
        self.manager.instances[A] = self.manager._mk(A, STATUS_ONLINE)
        host = FakeHost()
        host.bots = [
            {"owner": A, "id": 111, "username": "one", "running": True,
             "token": "t1"},
        ]
        self.bot.host = host
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uview:{A}", msg)), None)
        kb = self._flat_kb(msg.last_kwargs["reply_markup"])
        self.assertIn(("⏹ Stop Userbot", f"uub:{A}", "danger"), kb)
        self.assertIn(("⏹ Stop Bots", f"ubstop:{A}", "danger"), kb)
        self.assertIn(("🔒 Lock Controls", f"ulock:{A}", "danger"), kb)
        # stopped state flips the controls to green Start buttons
        self.manager.instances[A].status = "stopped"
        host.bots[0]["running"] = False
        msg2 = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(OWNER, f"uview:{A}", msg2)), None)
        kb2 = self._flat_kb(msg2.last_kwargs["reply_markup"])
        self.assertIn(("▶️ Start Userbot", "uub:1001", "success"), kb2)
        self.assertIn(("▶️ Start Bots", f"ubstart:{A}", "success"), kb2)

    # ---------------------------------------------------------------- #
    # dashboard toggles: green Start when stopped, red Stop when running,
    # dash_start callback, and admin lock respected on dash controls
    # ---------------------------------------------------------------- #
    async def test_dashboard_kb_is_state_aware(self):
        self.manager.instances[A] = self.manager._mk(A, STATUS_ONLINE)
        kb = self._flat_kb(self.bot._dashboard_kb(A))
        self.assertIn(("⏹ Stop", "dash_stop", "danger"), kb)
        self.assertIn(("🔄 Restart", "dash_restart", "primary"), kb)
        self.assertNotIn("dash_start", [c for _, c, _ in kb])
        self.manager.instances[A].status = "stopped"
        kb2 = self._flat_kb(self.bot._dashboard_kb(A))
        self.assertIn(("▶️ Start", "dash_start", "success"), kb2)
        self.assertNotIn("dash_stop", [c for _, c, _ in kb2])

    async def test_dash_start_callback_starts_userbot(self):
        self.manager.instances[A] = self.manager._mk(A, "stopped")
        self.bot.app = FakeApp()
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "dash_start", msg)), None)
        self.assertEqual(self.manager.instances[A].status, "starting")
        self.assertEqual(self.manager.calls[-1], ("start", A))

    async def test_dash_controls_deny_locked_owner(self):
        self.manager.instances[A] = self.manager._mk(A, STATUS_ONLINE)
        self.db.save_settings(A, {"admin_locked": True})
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "dash_stop", msg)), None)
        self.assertIn(font3("locked your controls"), msg.replies[-1])
        self.assertEqual(self.manager.instances[A].status, STATUS_ONLINE,
                         "locked owner must not be able to stop their userbot")
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "dash_start", msg)), None)
        self.assertIn(font3("locked your controls"), msg.replies[-1])
        self.assertEqual(self.manager.instances[A].status, STATUS_ONLINE)

    async def test_quick_action_stop_denied_when_locked(self):
        self.manager.instances[A] = self.manager._mk(A, STATUS_ONLINE)
        self.db.save_settings(A, {"admin_locked": True})
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(A, "stop", msg)), None)
        self.assertEqual(self.manager.instances[A].status, STATUS_ONLINE,
                         "quick-action stop must be denied for a locked owner")
        self.assertIn(font3("locked your controls"), msg.replies[-1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
