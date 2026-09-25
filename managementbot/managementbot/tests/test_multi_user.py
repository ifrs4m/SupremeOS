"""Multi-user architecture tests (mock Telegram, no network).

Covers the requirements:
  T1  management-bot/manager boot
  T2  User A connects
  T3  User B connects
  T4  both clients online simultaneously
  T5  A's commands/tasks affect only A
  T6  B's commands/tasks affect only B
  T7  A's background task not visible in B
  T8  application restart -> sessions restored (T9 reconnect)
  T10 A disconnects while B stays online
  T11 A logs out
  T12 B unaffected
  T13-15 login state machine isolation (OTP/2FA handled per-user)
  T16 one account crashing does not kill the app
"""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from database import Database
from management_bot import LoginFlow, LOGIN_TTL
from session_manager import session_path_for
from userbot_manager import (STATUS_AUTH_REQUIRED, STATUS_ONLINE, STATUS_STOPPED,
                             UserbotManager)


class FakeClient:
    """Minimal stand-in for telethon.TelegramClient."""

    def __init__(self, owner_id, fail_first_connects=0, block_after_online=True,
                 raise_after_online=False):
        self.owner_id = owner_id
        self.fail_first_connects = fail_first_connects
        self.block_after_online = block_after_online
        self.raise_after_online = raise_after_online
        self._raised = False
        self.connect_calls = 0
        self.connected = False
        self.block = asyncio.Event()
        self.handlers = []

    def on(self, event):
        """telethon event decorator — records registrations for duplication checks."""
        def deco(fn):
            self.handlers.append(fn)
            return fn
        return deco

    async def connect(self):
        self.connect_calls += 1
        if self.connect_calls <= self.fail_first_connects:
            raise ConnectionError("simulated network failure")
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def is_user_authorized(self):
        return True

    async def get_me(self):
        return SimpleNamespace(id=self.owner_id,
                               first_name=f"User{self.owner_id}",
                               username=f"u{self.owner_id}")

    async def run_until_disconnected(self):
        if self.raise_after_online and not self._raised:
            self._raised = True
            raise ConnectionError("simulated network drop")
        if self.block_after_online:
            await self.block.wait()


def make_client_factory(owner_id, fail_first=0, block=True, raise_after=False):
    return lambda path, api_id, api_hash: FakeClient(
        owner_id, fail_first, block, raise_after)


class MultiUserTestCase(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="supreme_test_")
        self.db_path = str(Path(self.tmp) / "test.db")
        self.sessions_dir = Path(self.tmp) / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        # Point session_manager at the temp dir
        import session_manager as sm
        self._orig_dirs = (os.environ.get("SESSIONS_DIR"), os.environ.get("TEMP_DIR"))
        os.environ["SESSIONS_DIR"] = str(self.sessions_dir)
        os.environ["TEMP_DIR"] = str(Path(self.tmp) / "temp")
        sm.config.SESSIONS_DIR = str(self.sessions_dir)
        sm.config.TEMP_DIR = str(Path(self.tmp) / "temp")
        self.db = Database(self.db_path)

    async def asyncTearDown(self):
        try:
            await self.manager.shutdown()
        except AttributeError:
            pass
        self.db.close()
        import session_manager as sm
        d1, d2 = self._orig_dirs
        if d1 is None:
            os.environ.pop("SESSIONS_DIR", None)
        else:
            os.environ["SESSIONS_DIR"] = d1
        if d2 is None:
            os.environ.pop("TEMP_DIR", None)
        else:
            os.environ["TEMP_DIR"] = d2
        sm.config.SESSIONS_DIR = os.environ.get("SESSIONS_DIR", "sessions")
        sm.config.TEMP_DIR = os.environ.get("TEMP_DIR", "temp")

    async def _wait_status(self, owner_id, wanted, timeout=3.0):
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            s = self.manager.get_status(owner_id)
            if s["status"] == wanted:
                return s
            await asyncio.sleep(0.02)
        return self.manager.get_status(owner_id)

    def _make_manager(self, **kw):
        m = UserbotManager(self.db, supervisor_interval=0.3, **kw)
        self.manager = m
        return m

    # ---------------------------------------------------------------- #
    # T2/T3/T4  two users connect, both online simultaneously
    # ---------------------------------------------------------------- #
    async def test_two_users_online_together(self):
        m = self._make_manager(backoff_base=0.02, backoff_max=0.1)
        m.create_instance(1, client_factory=make_client_factory(1))
        m.create_instance(2, client_factory=make_client_factory(2))
        await m.start_all()

        s1 = await self._wait_status(1, STATUS_ONLINE)
        s2 = await self._wait_status(2, STATUS_ONLINE)
        self.assertEqual(s1["status"], STATUS_ONLINE)
        self.assertEqual(s2["status"], STATUS_ONLINE)
        self.assertEqual(s1["me_name"], "User1")
        self.assertEqual(s2["me_name"], "User2")

        # separate clients / state / tasks
        a, b = m.get_instance(1), m.get_instance(2)
        self.assertIsNot(a.client, b.client)
        self.assertIsNot(a.state, b.state)
        self.assertIsNot(a.tasks, b.tasks)

    # ---------------------------------------------------------------- #
    # T5/T6/T7  task isolation
    # ---------------------------------------------------------------- #
    async def test_task_isolation(self):
        m = self._make_manager(backoff_base=0.02, backoff_max=0.1)
        a = m.create_instance(1, client_factory=make_client_factory(1))
        b = m.create_instance(2, client_factory=make_client_factory(2))
        await m.start_all()
        await self._wait_status(1, STATUS_ONLINE)
        await self._wait_status(2, STATUS_ONLINE)

        async def dummy():
            while True:
                await asyncio.sleep(1)

        a.tasks.start(dummy(), 100, "spam")
        self.assertEqual(a.tasks.count(), 1)
        self.assertEqual(b.tasks.count(), 0, "A's task leaked into B")

        b.tasks.start(dummy(), 200, "react")
        self.assertEqual(b.tasks.count(), 1)
        a.tasks.cancel(100, "spam")
        self.assertEqual(a.tasks.count(), 0)
        self.assertEqual(b.tasks.count(), 1, "cancelling A's task touched B")

    # ---------------------------------------------------------------- #
    # T8/T9  restart -> sessions restored, both reconnect automatically
    # ---------------------------------------------------------------- #
    async def test_restore_accounts_from_db(self):
        m = self._make_manager(backoff_base=0.02, backoff_max=0.1,
                               client_factory=make_client_factory(999))
        # pre-register two accounts in the DB (as if they logged in before)
        for uid, fake_owner in ((11, 11), (12, 12)):
            self.db.save_account(owner_id=uid, api_id=0, api_hash="",
                                 phone=f"+1{uid}", session_file=session_path_for(uid),
                                 status="stopped", me_id=0, me_name="")
            Path(session_path_for(uid)).touch()
        m.client_factory = make_client_factory(999)  # any id, fake ignores it
        await m.restore_accounts()

        self.assertEqual(len(m.instances), 2)
        await self._wait_status(11, STATUS_ONLINE)
        await self._wait_status(12, STATUS_ONLINE)
        self.assertEqual(m.get_status(11)["status"], STATUS_ONLINE)
        self.assertEqual(m.get_status(12)["status"], STATUS_ONLINE)

    async def test_restore_marks_missing_session_auth_required(self):
        m = self._make_manager()
        self.db.save_account(owner_id=21, api_id=0, api_hash="",
                             phone="+121", session_file=session_path_for(21),
                             status="stopped")
        await m.restore_accounts()
        s = self.manager.get_status(21)
        self.assertEqual(s["status"], STATUS_AUTH_REQUIRED)

    # ---------------------------------------------------------------- #
    # T10  A disconnects while B remains online
    # ---------------------------------------------------------------- #
    async def test_disconnect_isolation(self):
        m = self._make_manager(backoff_base=0.02, backoff_max=0.1)
        a = m.create_instance(1, client_factory=make_client_factory(1))
        b = m.create_instance(2, client_factory=make_client_factory(2))
        await m.start_all()
        await self._wait_status(1, STATUS_ONLINE)
        await self._wait_status(2, STATUS_ONLINE)

        await m.disconnect_instance(1)
        s1 = m.get_status(1)["status"]
        self.assertIn(s1, ("stopped", "offline"), f"A should be stopped, got {s1}")
        self.assertEqual(m.get_status(2)["status"], STATUS_ONLINE, "B must stay online")
        self.assertEqual(a.client.connected, False)

    # ---------------------------------------------------------------- #
    # T11/T12  A logs out, B unaffected; session + DB row removed
    # ---------------------------------------------------------------- #
    async def test_logout_removes_only_a(self):
        m = self._make_manager(backoff_base=0.02, backoff_max=0.1)
        for uid in (1, 2):
            self.db.save_account(owner_id=uid, api_id=0, api_hash="",
                                 phone=f"+1{uid}", session_file=session_path_for(uid),
                                 status="stopped", me_id=0, me_name="")
            Path(session_path_for(uid)).touch()
        m.create_instance(1, client_factory=make_client_factory(1))
        m.create_instance(2, client_factory=make_client_factory(2))
        await m.start_all()
        await self._wait_status(1, STATUS_ONLINE)
        await self._wait_status(2, STATUS_ONLINE)

        session_a = session_path_for(1)
        Path(session_a).touch()
        self.assertTrue(os.path.exists(session_a))

        await m.remove_instance(1)
        self.assertIsNone(m.get_instance(1))
        self.assertFalse(os.path.exists(session_a), "session file must be deleted")
        self.assertIsNone(self.db.get_account(1), "DB row must be deleted")
        self.assertIsNotNone(self.db.get_account(2))
        self.assertEqual(m.get_status(2)["status"], STATUS_ONLINE, "B unaffected")

    # ---------------------------------------------------------------- #
    # T13-15  login flow isolation (OTP/2FA per user, no shared state)
    # ---------------------------------------------------------------- #
    async def test_login_flow_isolation(self):
        a = LoginFlow(100, 1)
        b = LoginFlow(200, 2)
        a.phone = "+911234567890"
        a.stage = "otp"
        b.phone = "+12025550123"
        b.stage = "phone"
        # independent objects — no cross-talk possible
        self.assertEqual(a.user_id, 100)
        self.assertEqual(b.user_id, 200)
        self.assertNotEqual(a.stage, b.stage)
        self.assertNotEqual(a.phone, b.phone)
        self.assertFalse(a.expired())
        self.assertFalse(b.expired())

    def test_login_flow_expiry(self):
        flow = LoginFlow(300, 1)
        flow.created_at -= (LOGIN_TTL + 10)
        self.assertTrue(flow.expired())

    # ---------------------------------------------------------------- #
    # T16  A crashes repeatedly, B never affected, A recovers (backoff)
    # ---------------------------------------------------------------- #
    async def test_crash_isolation_and_reconnect(self):
        m = self._make_manager(backoff_base=0.02, backoff_max=0.1)
        # A fails the first 2 connects, then connects fine
        m.create_instance(1, client_factory=make_client_factory(1, fail_first=2))
        m.create_instance(2, client_factory=make_client_factory(2))
        await m.start_all()

        await self._wait_status(2, STATUS_ONLINE)
        self.assertEqual(m.get_status(2)["status"], STATUS_ONLINE)

        # A should recover on its own (backoff loop)
        s1 = await self._wait_status(1, STATUS_ONLINE, timeout=5.0)
        self.assertEqual(s1["status"], STATUS_ONLINE)
        self.assertEqual(m.get_status(2)["status"], STATUS_ONLINE)

    async def test_disconnect_reconnect_notifications(self):
        m = self._make_manager(backoff_base=0.02, backoff_max=0.1)
        msgs = []

        async def notifier(owner_id, text):
            msgs.append((owner_id, text))

        m.set_notifier(notifier)
        m.create_instance(1, client_factory=make_client_factory(
            1, raise_after=True))
        await m.start_all()
        s1 = await self._wait_status(1, STATUS_ONLINE)
        self.assertEqual(s1["status"], STATUS_ONLINE)
        # network drop -> automatic reconnect
        s1 = await self._wait_status(1, STATUS_ONLINE, timeout=5.0)
        self.assertEqual(s1["status"], STATUS_ONLINE)
        self.assertEqual(m.get_status(1)["reconnects"], 1)
        joined = " | ".join(t for _, t in msgs)
        self.assertIn("disconnected", joined,
                      "owner is DM'd about the disconnect")
        self.assertIn("reconnected", joined,
                      "owner is DM'd when it reconnects")

    async def test_stop_keeps_session_and_manager_survives(self):
        m = self._make_manager(backoff_base=0.02, backoff_max=0.1)
        m.create_instance(1, client_factory=make_client_factory(1))
        await m.start_all()
        await self._wait_status(1, STATUS_ONLINE)
        await m.stop_instance(1)
        self.assertEqual(m.get_status(1)["status"], STATUS_STOPPED)
        # can restart
        await m.restart_instance(1)
        await self._wait_status(1, STATUS_ONLINE)

    async def test_no_handler_duplication_on_restart(self):
        m = self._make_manager(backoff_base=0.02, backoff_max=0.1)
        inst = m.create_instance(1, client_factory=make_client_factory(1))
        await m.start_all()
        await self._wait_status(1, STATUS_ONLINE)
        handlers_first = len(inst.client.handlers)
        self.assertGreater(handlers_first, 0, "modules must register handlers")
        # reconnect (restart) — same client, must NOT register again
        await m.restart_instance(1)
        await self._wait_status(1, STATUS_ONLINE)
        self.assertEqual(len(inst.client.handlers), handlers_first,
                         "restart must not duplicate handlers")


if __name__ == "__main__":
    unittest.main(verbosity=2)
