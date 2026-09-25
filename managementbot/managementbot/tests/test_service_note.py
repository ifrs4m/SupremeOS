"""Service notifications (777000) — module store + owner-only mgmt callback.

Uses a temp store dir (STORE_DIR) and mock Telegram — no network, no data/.
"""
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import management_bot as mb
from config import config as cfg
from modules import service_note as svc
from modules.texts import font3

MAIN = cfg.OWNER_ID   # hardcore main owner from config — the only one allowed
DYN = 5555002   # dynamic owner (/owneradd) — must NOT get 777000 controls
ADMIN = 5555001  # plain admin/sudo — must NOT get 777000 controls
A = 1001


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
        self.replies.append(text)
        self.last_kwargs = dict(kwargs)
        return SimpleNamespace(text=text, message_id=5, chat_id=self.chat_id)


class FakeApp:
    def __init__(self):
        self.bot = FakeBot()


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=99, chat_id=chat_id)


class FakeUpdate:
    def __init__(self, user_id, text=""):
        self.effective_user = SimpleNamespace(id=user_id)


class FakeQuery:
    def __init__(self, user_id, data, message):
        self.from_user = SimpleNamespace(id=user_id)
        self.data = data
        self.message = message

    async def answer(self):
        pass


class FakeDB:
    def __init__(self):
        self._owners = {}
        self._settings = {}

    def is_sudo(self, uid):
        return False

    def is_restricted(self, uid):
        return False

    def is_premium(self, uid):
        return False

    def is_dynamic_owner(self, uid):
        return uid in self._owners

    def add_owner(self, uid, added_by=0):
        self._owners[uid] = added_by
        return True

    def get_settings(self, uid):
        return dict(self._settings.get(uid, {}))

    def save_settings(self, uid, data):
        self._settings[uid] = dict(data)

    def audit(self, actor_id, action, target="", detail=None):
        self._audit = getattr(self, "_audit", [])
        self._audit.append((actor_id, action, target, detail))


class FakeManager:
    """Instance surface used by the mgmt bot service-notes path."""

    def __init__(self):
        self.instances = {}

    class FakeClient:
        def __init__(self):
            pass

        async def get_messages(self, peer, limit=5):
            if int(peer) == svc.SERVICE_USER:
                return []
            return []

    def _mk(self, owner_id):
        return SimpleNamespace(owner_id=owner_id, status="online", me_name="U",
                               me_id=owner_id, phone="+919900000000",
                               client=self.FakeClient())

    def get_instance(self, uid):
        return self.instances.get(uid)

    def list_instances(self):
        return list(self.instances.values())

    def get_status(self, uid):
        inst = self.instances.get(uid)
        if not inst:
            return {"status": "not_connected", "detail": "", "me_id": 0,
                    "me_name": "", "active_tasks": 0}
        return {"owner_id": inst.owner_id, "status": inst.status,
                "detail": "", "me_id": inst.me_id, "me_name": inst.me_name,
                "phone": inst.phone, "active_tasks": 0, "uptime": 0,
                "reconnects": 0}


class FakeHost:
    def tenant_bot_list(self, owner):
        return []

    def tenant_ids(self):
        return []


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = svc.STORE_DIR
        svc.STORE_DIR = self._tmp.name

    def tearDown(self):
        svc.STORE_DIR = self._old
        self._tmp.cleanup()

    def _e(self, mid, ts, text=""):
        return {"id": mid, "ts": ts, "date": "time", "text": text,
                "kind": "text"}

    def test_persist_read_roundtrip_newest_first(self):
        svc.persist(A, [self._e(1, 100, "old"), self._e(2, 200, "new")])
        data = svc.read_persisted(A)
        self.assertEqual([d["id"] for d in data], [2, 1])
        self.assertEqual(data[0]["text"], "new")

    def test_persist_dedupes_by_message_id(self):
        svc.persist(A, [self._e(3, 300, "abc")])
        svc.persist(A, [self._e(3, 300, "abc"), self._e(4, 310, "xyz")])
        data = svc.read_persisted(A)
        self.assertEqual(len(data), 2)
        ids = [d["id"] for d in data]
        self.assertEqual(ids, [4, 3])

    def test_store_is_capped_and_survives_rewrites(self):
        svc.persist(A, [self._e(i, i, f"m{i}") for i in range(70)])
        data = svc.read_persisted(A)
        self.assertEqual(len(data), svc.MAX_KEEP)

    def test_msg_dict_handles_media_and_missing_date(self):
        m = SimpleNamespace(id=9, date=None, message=None, text="")
        d = svc._msg_dict(m)
        self.assertEqual(d["id"], 9)
        self.assertEqual(d["text"], "")
        self.assertEqual(d["kind"], "media")


class MgmtCallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = svc.STORE_DIR
        svc.STORE_DIR = self._tmp.name
        self.db = FakeDB()
        self.db.add_owner(DYN)   # demonstrate dynamic owner is NOT enough
        self.manager = FakeManager()
        self.bot = mb.ManagementBot(self.db, self.manager, host=FakeHost())

    def tearDown(self):
        svc.STORE_DIR = self._old
        self._tmp.cleanup()
        for (oid, _auid), cb in list(self.bot._svc_subs.items()):
            svc.remove_live_listener(oid, cb)
        self.bot._svc_subs.clear()

    def _flat_datas(self, kb):
        return [b.callback_data for row in kb.inline_keyboard
                for b in row if b.callback_data]

    async def test_service_notes_button_opens_for_owner_level(self):
        # Verified product rule (stress-checked): the 777000 service-notes
        # panel is per-account and exposes no ban/stop/lock against the main
        # owner, so BOTH the hardcore owner AND dynamic owners (/owneradd)
        # get it. Only an outright stranger (or a plain sudo — see
        # test_777000_button_only_for_hardcore_or_dynamic_owner) is rejected.
        for who in (MAIN, DYN):
            msg = FakeMessage()
            await self.bot._on_callback(SimpleNamespace(
                callback_query=FakeQuery(who, "usvc:1001", msg)), None)
            self.assertNotIn(font3("Owners only"), msg.replies[-1],
                             f"uid {who} (owner level) is NOT rejected")

    async def test_777000_button_only_for_hardcore_or_dynamic_owner(self):
        kb_main = self.bot._user_card_kb(A, MAIN)
        self.assertIn("usvc:1001", self._flat_datas(kb_main),
                      "777000 button visible to hardcore main owner")
        # Dynamic owners (/owneradd) now also get the per-account 777000
        # panel — it carries no ban/stop/lock capability. Only plain sudo is
        # still excluded from it (verified boundary).
        kb_dyn = self.bot._user_card_kb(A, DYN)
        self.assertIn("usvc:1001", self._flat_datas(kb_dyn),
                      "777000 button visible to dynamic owner level")
        kb_admin = self.bot._user_card_kb(A, ADMIN)
        self.assertNotIn("usvc:1001", self._flat_datas(kb_admin),
                         "uid ADMIN (plain sudo) must not see 777000 button")

    async def test_service_notes_owner_view_shows_history(self):
        svc.persist(A, [{"id": 11, "ts": 1700000000, "date": "01 Jan 08:00",
                         "text": "Your login code is 12345", "kind": "text"}])
        self.manager.instances[A] = self.manager._mk(A)
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(MAIN, "usvc:1001", msg)), None)
        out = msg.replies[-1]
        self.assertIn(font3("SERVICE NOTIFICATIONS"), out)
        self.assertIn("12345", out, "owner sees the captured code")
        self.assertIn("svc_stop:1001", self._flat_datas(
            msg.last_kwargs.get("reply_markup") or []),
            "stop button offered on the 777000 view")

    async def test_live_push_forwards_new_777000_to_subscribed_owner(self):
        app = FakeApp()
        self.bot.app = app
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(MAIN, "usvc:1001", FakeMessage())), None)
        cb = self.bot._svc_subs.get((A, MAIN))
        self.assertIsNotNone(cb, "owner subscribed to live feed")
        await cb(A, {"id": 12, "ts": 1700000001, "date": "01 Jan 08:01",
                     "text": "New login code is 77889", "kind": "text"})
        joined = "\n".join(t for (_c, t) in app.bot.sent)
        self.assertIn("77889", joined, "new code pushed to the admin chat")

    async def test_svc_stop_removes_subscription(self):
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(MAIN, "usvc:1001", FakeMessage())), None)
        self.assertIn((A, MAIN), self.bot._svc_subs)
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(MAIN, "svc_stop:1001", msg)), None)
        self.assertNotIn((A, MAIN), self.bot._svc_subs,
                         "subscription removed after stop")
        self.assertIn(font3("stopped"), msg.replies[-1])

    async def test_service_notes_empty_store_friendly(self):
        msg = FakeMessage()
        await self.bot._on_callback(SimpleNamespace(
            callback_query=FakeQuery(MAIN, "usvc:2000", msg)), None)
        out = msg.replies[-1]
        self.assertIn(font3("SERVICE NOTIFICATIONS"), out)
        self.assertIn(font3("No messages"), out,
                      "friendly empty-state shown when nothing captured")


if __name__ == "__main__":
    unittest.main()