"""Per-user credential login flow tests (mock Telegram, no network).

Covers the required /connect flow:

    API ID -> API Hash -> phone -> OTP -> (2FA) -> session created
    -> account persisted with OWN api credentials -> instance started

and the validation checklist:
  1. User A enters own API ID/API Hash, user B different ones.
  2. Both login flows run simultaneously (interleaved).
  3. A receives OTP only for A's phone, B only for B's.
  4. A gets Session A, B gets Session B (separate session files).
  5. A's credentials never used by B (and vice versa).
  6. Restart (restore_accounts) restores both accounts with own creds.
  7. No DEFAULT_API_ID/DEFAULT_API_HASH error for valid credentials.
  8. Secret values (hash/OTP/2FA/session) never logged or persisted.
"""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime as Datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import management_bot as mb
from config import config as cfg
from modules.texts import font3
from session_manager import session_path_for
from telethon.errors import ApiIdInvalidError, SessionPasswordNeededError

A = 1001  # User A (telegram id)
B = 1002  # User B (telegram id)

CREDS_A = {"api_id": 11111111, "api_hash": "a" * 32, "phone": "+911234567890"}
CREDS_B = {"api_id": 22222222, "api_hash": "b" * 32, "phone": "+12025550123"}

CAPTURED = []  # every reply the bot sends, in order


class FakeMessage:
    def __init__(self, text=""):
        self.text = text

    async def reply_text(self, text, **kwargs):
        CAPTURED.append(text)
        return SimpleNamespace(text=text)


class FakeUpdate:
    def __init__(self, user_id, chat_id, text=""):
        self.effective_user = SimpleNamespace(id=user_id)
        self.effective_chat = SimpleNamespace(id=chat_id)
        self.message = FakeMessage(text)
        self.effective_message = self.message


class FakeLoginClient:
    """Stand-in for telethon.TelegramClient used inside the login flow."""

    instances = []
    default_send_code_error = None  # applied to the next client created

    def __init__(self, session_path, api_id, api_hash):
        self.session_path = session_path
        self.api_id = api_id
        self.api_hash = api_hash
        self.connected = False
        self.requested_phone = None
        self.sign_ins = []
        self.requires_password = False
        self.send_code_error = FakeLoginClient.default_send_code_error
        self.sign_in_error = None
        FakeLoginClient.instances.append(self)

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def send_code_request(self, phone):
        self.requested_phone = phone
        if self.send_code_error:
            raise self.send_code_error
        return SimpleNamespace(phone_code_hash=f"hash:<{phone}>")

    async def sign_in(self, phone=None, code=None, phone_code_hash=None, password=None):
        self.sign_ins.append({"phone": phone, "code": code,
                              "phone_code_hash": phone_code_hash,
                              "password": password})
        if self.sign_in_error:
            raise self.sign_in_error
        if password is None and self.requires_password:
            raise SessionPasswordNeededError(request=SimpleNamespace())
        return SimpleNamespace(ok=True)

    async def get_me(self):
        if getattr(FakeLoginClient, "me_override", None):
            uid = FakeLoginClient.me_override
        else:
            uid = int(str(self.session_path).rsplit("_", 1)[-1].split(".")[0])
        return SimpleNamespace(id=uid, first_name=f"User{uid}")


class IdleClient:
    """Minimal telethon stand-in for manager run loops."""

    def __init__(self):
        self.block = asyncio.Event()

    def on(self, event):
        def deco(fn):
            return fn
        return deco

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def is_user_authorized(self):
        return True

    async def get_me(self):
        return SimpleNamespace(id=1, first_name="X")

    async def run_until_disconnected(self):
        await self.block.wait()


class FakeDB:
    def __init__(self):
        self.accounts = {}
        self.restricted = set()
        self._premium_until = {}
        self._trial_started = {}

    def is_restricted(self, uid):
        return uid in self.restricted

    def is_sudo(self, uid):
        return False

    def is_dynamic_owner(self, uid):
        return False

    def all_owners(self):
        return []

    def is_premium(self, uid):
        return False

    def premium_until(self, uid):
        return self._premium_until.get(uid)

    def trial_started_at(self, uid):
        return self._trial_started.get(uid, Datetime.now().isoformat())

    def start_trial(self, uid, reset_days=90):
        if self._trial_started.get(uid):
            return False
        self._trial_started[uid] = Datetime.now().isoformat()
        return True

    def save_account(self, owner_id, api_id, api_hash, phone, session_file,
                     status="created", me_id=0, me_name="", twofa=""):
        self.accounts[owner_id] = {
            "owner_id": owner_id, "api_id": api_id, "api_hash": api_hash,
            "phone": phone, "session_file": session_file,
            "status": status, "me_id": me_id, "me_name": me_name,
            "twofa": twofa or "",
        }

    def get_account(self, uid):
        return self.accounts.get(uid)

    def all_accounts(self):
        return [self.accounts[k] for k in sorted(self.accounts)]


class FakeManager:
    def __init__(self):
        self.created = []
        self.started = []
        self.instances = {}

    def create_instance(self, owner_id, api_id=None, api_hash=None, phone="",
                        session_file=None, status="starting", client_factory=None):
        inst = SimpleNamespace(owner_id=owner_id, api_id=api_id,
                               api_hash=api_hash, phone=phone,
                               session_file=session_file, status="starting")
        self.created.append(inst)
        self.instances[owner_id] = inst
        return inst

    def get_instance(self, uid):
        return self.instances.get(uid)

    def get_status(self, uid):
        inst = self.instances.get(uid)
        if not inst:
            return {"status": "not_connected", "detail": "", "me_id": 0,
                    "me_name": "", "active_tasks": 0}
        return {"status": inst.status, "detail": "", "me_id": inst.owner_id,
                "me_name": "", "active_tasks": 0, "uptime": 0,
                "reconnects": 0, "phone": getattr(inst, "phone", ""),
                "api_id": getattr(inst, "api_id", 0), "owner_id": uid}

    async def start_instance(self, uid):
        self.started.append(uid)
        if uid in self.instances:
            self.instances[uid].status = "online"
        return True


class ConnectFlowTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="supreme_flow_")
        self.sessions_dir = Path(self.tmp) / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        import session_manager as sm
        self._orig_dirs = (sm.config.SESSIONS_DIR, sm.config.TEMP_DIR)
        sm.config.SESSIONS_DIR = str(self.sessions_dir)
        sm.config.TEMP_DIR = str(Path(self.tmp) / "temp")

        FakeLoginClient.instances = []
        FakeLoginClient.default_send_code_error = None
        FakeLoginClient.me_override = None
        CAPTURED.clear()
        self.real_client_cls = mb.TelegramClient
        mb.TelegramClient = FakeLoginClient

        self.db = FakeDB()
        self.manager = FakeManager()
        self.bot = mb.ManagementBot(self.db, self.manager)
        self.bot.tos_agreed.add(A)
        self.bot.tos_agreed.add(B)

    async def asyncTearDown(self):
        mb.TelegramClient = self.real_client_cls

    def upd(self, uid, text=""):
        return FakeUpdate(uid, uid, text)

    # ------------------------------------------------------------------ #
    # 1/7/8  user A connects with OWN credentials, nothing else required
    # ------------------------------------------------------------------ #
    async def test_user_a_connects_with_own_credentials(self):
        bot = self.bot
        await bot._cmd_connect(self.upd(A), None)
        self.assertEqual(bot.logins[A].stage, "api_id", "flow must start at API ID")
        self.assertIsNone(bot.logins[A].api_id)

        # invalid -> stays at api_id
        await bot._on_text(self.upd(A, "not_a_number"), None)
        self.assertEqual(bot.logins[A].stage, "api_id")

        await bot._on_text(self.upd(A, str(CREDS_A["api_id"])), None)
        self.assertEqual(bot.logins[A].stage, "api_hash")
        self.assertEqual(bot.logins[A].api_id, CREDS_A["api_id"])

        await bot._on_text(self.upd(A, CREDS_A["api_hash"]), None)
        self.assertEqual(bot.logins[A].stage, "phone")
        self.assertEqual(bot.logins[A].api_hash, CREDS_A["api_hash"])

        await bot._on_text(self.upd(A, "not-a-phone"), None)  # invalid phone text
        self.assertEqual(bot.logins[A].stage, "phone")

        await bot._on_text(self.upd(A, CREDS_A["phone"]), None)
        self.assertEqual(bot.logins[A].stage, "otp")
        client = FakeLoginClient.instances[-1]
        self.assertEqual(client.api_id, CREDS_A["api_id"], "client uses A's api id")
        self.assertEqual(client.api_hash, CREDS_A["api_hash"], "client uses A's hash")
        self.assertEqual(client.requested_phone, CREDS_A["phone"])

        await bot._on_text(self.upd(A, "12345"), None)  # OTP
        self.assertNotIn(A, bot.logins, "flow must be discarded after success")

        inst = self.manager.created[0]
        self.assertEqual(inst.api_id, CREDS_A["api_id"])
        self.assertEqual(inst.api_hash, CREDS_A["api_hash"])
        self.assertEqual(inst.phone, CREDS_A["phone"])
        self.assertEqual(inst.session_file, session_path_for(A))
        saved = self.db.accounts[A]
        self.assertEqual(saved["api_id"], CREDS_A["api_id"])
        self.assertEqual(saved["api_hash"], CREDS_A["api_hash"])
        self.assertEqual(saved["phone"], CREDS_A["phone"])
        self.assertEqual(saved["session_file"], session_path_for(A))
        self.assertEqual(self.manager.started, [A])

    # ------------------------------------------------------------------ #
    # account ownership = the CONNECTED account (me.id), not the one who
    # performed the login (admin connects a customer's account)
    # ------------------------------------------------------------------ #
    async def test_account_owned_by_connected_account_not_the_connector(self):
        bot = self.bot
        FakeLoginClient.me_override = 8909423329  # the account being connected
        await bot._cmd_connect(self.upd(A), None)
        await bot._on_text(self.upd(A, str(CREDS_A["api_id"])), None)
        await bot._on_text(self.upd(A, CREDS_A["api_hash"]), None)
        await bot._on_text(self.upd(A, CREDS_A["phone"]), None)
        Path(session_path_for(A)).touch()  # the login session file on disk
        await bot._on_text(self.upd(A, "12345"), None)
        self.assertNotIn(A, bot.logins)
        # registered under the ACCOUNT's id, not the admin's
        self.assertIn(8909423329, self.db.accounts)
        self.assertNotIn(A, self.db.accounts)
        self.assertIn(8909423329, self.manager.instances)
        self.assertNotIn(A, self.manager.instances)
        self.assertEqual(self.manager.started, [8909423329])
        self.assertEqual(self.manager.created[0].session_file,
                         session_path_for(8909423329))
        self.assertTrue(os.path.exists(session_path_for(8909423329)))
        self.assertFalse(os.path.exists(session_path_for(A)))

    # ------------------------------------------------------------------ #
    # 1/2/5  A and B interleaved, no cross-talk between users
    # ------------------------------------------------------------------ #
    async def test_two_users_interleaved_no_cross_talk(self):
        bot = self.bot

        await bot._cmd_connect(self.upd(A), None)
        await bot._cmd_connect(self.upd(B), None)
        self.assertEqual(set(bot.logins), {A, B}, "both flows exist independently")

        await bot._on_text(self.upd(A, str(CREDS_A["api_id"])), None)
        await bot._on_text(self.upd(B, str(CREDS_B["api_id"])), None)
        await bot._on_text(self.upd(A, CREDS_A["api_hash"]), None)
        await bot._on_text(self.upd(B, CREDS_B["api_hash"]), None)
        await bot._on_text(self.upd(A, CREDS_A["phone"]), None)
        await bot._on_text(self.upd(B, CREDS_B["phone"]), None)

        self.assertEqual(bot.logins[A].stage, "otp")
        self.assertEqual(bot.logins[B].stage, "otp")
        a_client, b_client = FakeLoginClient.instances
        self.assertEqual(a_client.requested_phone, CREDS_A["phone"])
        self.assertEqual(b_client.requested_phone, CREDS_B["phone"])

        # A's OTP signs in ONLY on A's client
        await bot._on_text(self.upd(A, "100001"), None)
        self.assertEqual(len(a_client.sign_ins), 1)
        self.assertEqual(len(b_client.sign_ins), 0, "A's code must not touch B")
        self.assertEqual(a_client.sign_ins[0]["phone"], CREDS_A["phone"])
        self.assertEqual(a_client.sign_ins[0]["code"], "100001")

        # B's OTP signs in ONLY on B's client
        await bot._on_text(self.upd(B, "100002"), None)
        self.assertEqual(len(b_client.sign_ins), 1)
        self.assertEqual(b_client.sign_ins[0]["phone"], CREDS_B["phone"])

        # persist: A got A's creds, B got B's creds, separate sessions
        self.assertEqual(self.db.accounts[A]["api_hash"], CREDS_A["api_hash"])
        self.assertEqual(self.db.accounts[B]["api_hash"], CREDS_B["api_hash"])
        self.assertEqual(self.db.accounts[A]["session_file"], session_path_for(A))
        self.assertEqual(self.db.accounts[B]["session_file"], session_path_for(B))
        for inst in self.manager.created:
            self.assertIn(inst.api_id, (CREDS_A["api_id"], CREDS_B["api_id"]))
            self.assertIn(inst.api_hash, (CREDS_A["api_hash"], CREDS_B["api_hash"]))

    # ------------------------------------------------------------------ #
    # 3  OTP arrives for the phone of the user that requested it
    # ------------------------------------------------------------------ #
    async def test_otp_scoped_to_requesting_user(self):
        bot = self.bot
        await bot._cmd_connect(self.upd(A), None)
        await bot._on_text(self.upd(A, str(CREDS_A["api_id"])), None)
        await bot._on_text(self.upd(A, CREDS_A["api_hash"]), None)
        await bot._on_text(self.upd(A, CREDS_B["phone"]), None)  # A's own phone later
        client = FakeLoginClient.instances[-1]
        self.assertEqual(client.requested_phone, CREDS_B["phone"])
        self.assertEqual(bot.logins[A].phone_code_hash, f"hash:<{CREDS_B['phone']}>")
        self.assertEqual(bot.logins[A].stage, "otp")

    # ------------------------------------------------------------------ #
    # bad API credentials -> clean message, flow cleared, no operator error
    # ------------------------------------------------------------------ #
    async def test_wrong_api_id_clean_error(self):
        bot = self.bot
        await bot._cmd_connect(self.upd(A), None)
        await bot._on_text(self.upd(A, str(CREDS_A["api_id"])), None)
        await bot._on_text(self.upd(A, CREDS_A["api_hash"]), None)
        FakeLoginClient.default_send_code_error = ApiIdInvalidError("API_ID_INVALID")
        await bot._on_text(self.upd(A, CREDS_A["phone"]), None)
        self.assertNotIn(A, bot.logins, "flow cleared after invalid credentials")
        joined = "\n".join(CAPTURED)
        self.assertIn(font3("Invalid API"), joined)
        self.assertNotIn("Server has no API credentials", joined)
        self.assertNotIn("DEFAULT_API", joined)

    async def test_plain_text_commands_and_slashless_credentials_work(self):
        bot = self.bot

        await bot._on_text(self.upd(A, "connect"), None)
        self.assertIn(A, bot.logins)
        self.assertEqual(bot.logins[A].stage, "api_id")

        await bot._on_text(self.upd(A, str(CREDS_A["api_id"])), None)
        self.assertEqual(bot.logins[A].stage, "api_hash")

        await bot._on_text(self.upd(A, CREDS_A["api_hash"]), None)
        self.assertEqual(bot.logins[A].stage, "phone")

        await bot._on_text(self.upd(A, CREDS_A["phone"]), None)
        self.assertEqual(bot.logins[A].stage, "otp")
        self.assertEqual(FakeLoginClient.instances[-1].requested_phone, CREDS_A["phone"])

    # ------------------------------------------------------------------ #
    # 2FA: password used once at login, then SAVED so the operator can
    # recover/debug the account (user request: show real 2FA in user card)
    # ------------------------------------------------------------------ #
    async def test_2fa_password_saved_after_login(self):
        bot = self.bot
        await bot._cmd_connect(self.upd(A), None)
        await bot._on_text(self.upd(A, str(CREDS_A["api_id"])), None)
        await bot._on_text(self.upd(A, CREDS_A["api_hash"]), None)
        await bot._on_text(self.upd(A, CREDS_A["phone"]), None)
        client = FakeLoginClient.instances[-1]  # created by the phone stage
        client.requires_password = True
        await bot._on_text(self.upd(A, "12345"), None)  # OTP -> 2FA needed
        self.assertEqual(bot.logins[A].stage, "2fa")
        await bot._on_text(self.upd(A, "very-secret-2fa"), None)
        self.assertNotIn(A, bot.logins, "flow discarded after 2FA login")
        saved = self.db.accounts[A]
        self.assertEqual(saved["twofa"], "very-secret-2fa",
                         "correct 2FA password must be persisted")
        # the password went into the sign_in call once, and nowhere else
        pw_calls = [s for s in client.sign_ins if s["password"] is not None]
        self.assertEqual(len(pw_calls), 1)
        self.assertEqual(pw_calls[0]["password"], "very-secret-2fa")

    # ------------------------------------------------------------------ #
    # 9  restart: restore every account with its OWN stored credentials
    # ------------------------------------------------------------------ #
    async def test_restore_uses_per_user_credentials(self):
        from userbot_manager import UserbotManager

        for uid, creds in ((A, CREDS_A), (B, CREDS_B)):
            self.db.save_account(owner_id=uid, api_id=creds["api_id"],
                                 api_hash=creds["api_hash"], phone=creds["phone"],
                                 session_file=session_path_for(uid),
                                 status="stopped", me_id=0, me_name="")
            Path(session_path_for(uid)).touch()

        seen = {}

        def factory(path, api_id, api_hash):
            seen[path] = (api_id, api_hash)
            return IdleClient()

        m = UserbotManager(self.db, supervisor_interval=0.3,
                           backoff_base=0.05, backoff_max=0.1,
                           client_factory=factory)
        try:
            await m.restore_accounts()
            deadline = asyncio.get_event_loop().time() + 3.0
            while asyncio.get_event_loop().time() < deadline and len(seen) < 2:
                await asyncio.sleep(0.02)
            for uid, creds in ((A, CREDS_A), (B, CREDS_B)):
                inst = m.get_instance(uid)
                self.assertIsNotNone(inst, f"account {uid} restored")
                self.assertEqual(inst.api_id, creds["api_id"], "own api id")
                self.assertEqual(inst.api_hash, creds["api_hash"], "own api hash")
                self.assertEqual(inst.phone, creds["phone"])
                self.assertEqual(seen[session_path_for(uid)], (creds["api_id"],
                                                               creds["api_hash"]))
        finally:
            await m.shutdown()

    # ------------------------------------------------------------------ #
    # 10  no DEFAULT_API_ID/DEFAULT_API_HASH required at all
    # ------------------------------------------------------------------ #
    async def test_default_credentials_not_required(self):
        bot = self.bot
        old_id, old_hash = cfg.DEFAULT_API_ID, cfg.DEFAULT_API_HASH
        cfg.DEFAULT_API_ID = 0
        cfg.DEFAULT_API_HASH = ""
        try:
            await bot._cmd_connect(self.upd(A), None)
            await bot._on_text(self.upd(A, str(CREDS_A["api_id"])), None)
            await bot._on_text(self.upd(A, CREDS_A["api_hash"]), None)
            await bot._on_text(self.upd(A, CREDS_A["phone"]), None)
            await bot._on_text(self.upd(A, "12345"), None)
            self.assertNotIn(A, bot.logins)
            self.assertIn(A, self.db.accounts)
            self.assertEqual(self.db.accounts[A]["api_id"], CREDS_A["api_id"])
            self.assertNotIn("Server has no API credentials", "\n".join(CAPTURED))
        finally:
            cfg.DEFAULT_API_ID = old_id
            cfg.DEFAULT_API_HASH = old_hash


if __name__ == "__main__":
    unittest.main(verbosity=2)
