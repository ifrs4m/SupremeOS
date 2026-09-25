"""Broadcast + ghost-admin sweep + dashboard button-strip fix.

Mock Telegram — no network. Reuses the fakes from test_commands.
"""
import sys
import unittest
from datetime import datetime as Datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import management_bot as mb
from config import config as cfg

from tests.test_commands import (A, OTHER, OWNER, CAPTURED, FakeApp,
                                 FakeDB, FakeHost, FakeManager, FakeMessage,
                                 FakeQuery, FakeUpdate)
from modules.texts import font3

from telethon.tl.types import User as TeleUser
from telegram import InlineKeyboardButton, InlineKeyboardMarkup


def _datas(kb):
    out = []
    if isinstance(kb, InlineKeyboardMarkup):
        kb = kb.inline_keyboard
    for row in kb or []:
        for b in row:
            out.append(b.callback_data)
    return out


class _Perms:
    def __init__(self, is_admin):
        self.is_admin = is_admin


class FakeGhostClient:
    """Userbot stand-in: dialogs, "me" admin map, worker admin map,
    records every TL request + send_message."""

    def __init__(self, dialogs, me_admin=(), worker_admin=(), fail=False,
                 entity_id=900):
        self.dialogs = dialogs
        self.me_admin = set(me_admin)
        self.worker_admin = set(worker_admin)
        self.fail = fail
        self.entity_id = entity_id
        self.requests = []
        self.sent = []
        self.resolved = []

    async def get_entity(self, what):
        self.resolved.append(what)
        return SimpleNamespace(id=self.entity_id)

    async def get_dialogs(self):
        return self.dialogs

    async def get_permissions(self, cid, who):
        if who == "me" or str(who) == "me":
            return _Perms(cid in self.me_admin)
        if cid not in self.worker_admin:
            raise ValueError("The user is not a participant")
        return _Perms(True)

    async def send_message(self, cid, text, **kwargs):
        self.sent.append((cid, text))

    async def __call__(self, request):
        if self.fail:
            raise RuntimeError("simulated failure")
        self.requests.append(request)


def _grp(cid, dang=None, megagroup=True):
    attrs = {"id": cid, "broadcast": dang}
    if megagroup is not None:
        attrs["megagroup"] = megagroup
    return SimpleNamespace(id=cid, entity=SimpleNamespace(**attrs))


def _user(cid):
    ent = TeleUser(id=cid)
    return SimpleNamespace(id=cid, entity=ent)


class BroadcastGhostTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        CAPTURED.clear()
        self._own = (cfg.OWNER_ID, cfg.OWNER_IDS)
        cfg.OWNER_ID = OWNER
        cfg.OWNER_IDS = [str(OWNER)]
        self.db = FakeDB()
        self.manager = FakeManager()
        self.host = FakeHost()
        self.bot = mb.ManagementBot(self.db, self.manager, host=self.host)
        self.bot.app = FakeApp()

    def tearDown(self):
        cfg.OWNER_ID, cfg.OWNER_IDS = self._own

    def upd(self, uid, text=""):
        return FakeUpdate(uid, uid, text)

    # ---------------------------------------------------------------- #
    # dashboard: Broadcast button + no button-strip on the dashboard
    # ---------------------------------------------------------------- #
    def test_dashboard_broadcast_button_only_for_hardcore_owner(self):
        kb = self.bot._user_dash_kb([], 1, 1, 0, uid=OWNER)
        self.assertIn("bcast_pick", _datas(kb))
        for who in (OTHER, A, 0):
            kb2 = self.bot._user_dash_kb([], 1, 1, 0, uid=who)
            self.assertNotIn("bcast_pick", _datas(kb2),
                             f"uid {who} must not see Broadcast")

    async def test_callback_reply_track_false_skips_button_pool(self):
        q = FakeQuery(OWNER, "x", FakeMessage())
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("T",
                                                         callback_data="t")]])
        await self.bot._callback_reply(q, "hi", reply_markup=kb, track=False)
        self.assertNotIn(OWNER, self.bot._button_msgs,
                         "dashboard (track=False) must never be button-stripped")

    # ---------------------------------------------------------------- #
    # broadcast command + audience picker
    # ---------------------------------------------------------------- #
    async def test_cmd_bcast_rejects_non_owner(self):
        await self.bot._cmd_bcast(self.upd(OTHER), None)
        self.assertIn(font3("Owner only"), CAPTURED[-1])

    async def test_cmd_bcast_accepts_ttl_seconds_arg(self):
        r = await self.bot._cmd_bcast(self.upd(OWNER), SimpleNamespace(args=["45"]))
        if r:
            await r
        self.assertEqual(self.bot._bcast_ttl, 45)
        self.assertIn(font3("BROADCAST"), CAPTURED[-1])
        self.assertIn("**45", CAPTURED[-1])
        await self.bot._cmd_bcast(self.upd(OWNER), SimpleNamespace(args=["0"]))
        self.assertEqual(self.bot._bcast_ttl, 0, "0 = keep forever")

    async def test_cmd_bcast_bare_shows_current_ttl(self):
        self.bot._bcast_ttl = 60
        r = await self.bot._cmd_bcast(self.upd(OWNER), None)
        if r:
            await r
        self.assertIn("**60", CAPTURED[-1])

    async def test_bc_route_shows_duration_picker(self):
        self.bot._bcast_ttl = 12
        q = FakeQuery(OWNER, "bc:mgmt", FakeMessage())
        await self.bot._on_callback(SimpleNamespace(callback_query=q), None)
        self.assertEqual(self.bot._bcast_stage_route.get(OWNER), "mgmt",
                         "route staged until a duration is picked")
        kb = self.bot._bcast_dur_kb("mgmt")
        datas = _datas(kb)
        self.assertIn("bcd:0:mgmt", datas)
        self.assertIn("bcd:custom:mgmt", datas)

    async def test_bc_cancel_clears_wait_ttl(self):
        self.bot._bcast_wait[OWNER] = "mgmt"
        self.bot._bcast_wait_ttl[OWNER] = 5
        q = FakeQuery(OWNER, "bc_cancel", FakeMessage())
        await self.bot._on_callback(SimpleNamespace(callback_query=q), None)
        self.assertNotIn(OWNER, self.bot._bcast_wait_ttl)

    # ---------------------------------------------------------------- #
    # broadcast auto-delete (custom timing)
    # ---------------------------------------------------------------- #
    async def test_bcast_send_returns_delivery_refs(self):
        self._seed_users()
        _res, refs = await self.bot._bcast_send("mgmt", "gone soon")
        self.assertEqual(refs["app"], [(1001, 99), (2002, 99), (3003, 99)])
        self.assertEqual(refs["ub"], [])

    async def test_bcast_autodelete_deletes_app_messages(self):
        refs = {"app": [(1001, 11), (2002, 22)], "ub": []}
        await self.bot._bcast_autodelete(refs, 0)
        self.assertEqual(sorted(self.bot.app.bot.deleted),
                         [(1001, 11), (2002, 22)])

    async def test_broadcast_with_ttl_zero_keeps_messages(self):
        self._seed_users()
        self.bot._bcast_wait[OWNER] = "mgmt"
        self.bot._bcast_wait_ttl[OWNER] = 0
        await self.bot._on_text(self.upd(OWNER, "keep me"), None)
        self.assertEqual(self.bot.app.bot.deleted, [],
                         "ttl 0 = keep forever, nothing scheduled")

    async def test_broadcast_with_ttl_schedules(self):
        self._seed_users()
        self.bot._bcast_wait[OWNER] = "mgmt"
        self.bot._bcast_wait_ttl[OWNER] = 1
        await self.bot._on_text(self.upd(OWNER, "flash sale"), None)
        self.assertIn(font3("1s"), CAPTURED[-1], "summary mentions auto-delete ttl")

    async def test_bcd_permanent_no_autodelete(self):
        q = FakeQuery(OWNER, "bcd:0:mgmt", FakeMessage())
        await self.bot._on_callback(SimpleNamespace(callback_query=q), None)
        self.assertEqual(self.bot._bcast_wait_ttl.get(OWNER), 0)

    async def test_bcd_custom_timing_from_typed_text(self):
        self.bot._bcast_custom_wait[OWNER] = "mgmt"
        await self.bot._on_text(self.upd(OWNER, "10min"), None)
        self.assertEqual(self.bot._bcast_wait.get(OWNER), "mgmt")
        self.assertEqual(self.bot._bcast_wait_ttl.get(OWNER), 600)
        self.assertNotIn(OWNER, self.bot._bcast_custom_wait)

    async def test_bcd_custom_flow_bcasts_after_duration(self):
        self._seed_users()
        self.bot._bcast_custom_wait[OWNER] = "mgmt"
        await self.bot._on_text(self.upd(OWNER, "2h"), None)
        await self.bot._on_text(self.upd(OWNER, "custom timed msg"), None)
        got = [c for (c, _t) in self.bot.app.bot.sent]
        self.assertEqual(sorted(got), [1001, 2002, 3003])
        self.assertIn(font3("2h"), CAPTURED[-2], "duration shown when picked")

    # ---------------------------------------------------------------- #
    # user dashboard: send message to a user + the reply comes back
    # ---------------------------------------------------------------- #
    async def test_user_card_has_send_message_button(self):
        self.db.record_start(2002)
        kb = self.bot._user_card_kb(2002, OWNER)
        self.assertIn("umsg:2002", _datas(kb))

    async def test_umsg_callback_starts_capture(self):
        self.db.record_start(2002)
        q = FakeQuery(OWNER, "umsg:2002", FakeMessage())
        await self.bot._on_callback(SimpleNamespace(callback_query=q), None)
        self.assertEqual(self.bot._umsg_target.get(OWNER), 2002)
        self.assertIn("2002", q.message.replies[-1])

    async def test_team_message_delivered_with_reply_footer(self):
        self.bot._umsg_target[OWNER] = 2002
        await self.bot._on_text(self.upd(OWNER, "hello there"), None)
        got = [(c, t) for (c, t) in self.bot.app.bot.sent]
        sends = [t for (c, t) in got if c == 2002]
        self.assertEqual(len(sends), 1)
        self.assertTrue(sends[0].startswith("hello there"))
        self.assertIn("[Reply this msg to reply our team]", sends[0])
        self.assertNotIn(OWNER, self.bot._umsg_target, "wait consumed")
        self.assertEqual(self.bot._umsg_sent.get(2002)[0], 99,
                         "sent message tracked for reply routing")

    async def test_bang_line_captured_as_team_message(self):
        self.bot._umsg_target[OWNER] = 2002
        await self.bot._on_bang(self.upd(OWNER, "!urgent notice"), None)
        got = [t for (c, t) in self.bot.app.bot.sent if c == 2002]
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0].startswith("urgent notice"))

    async def test_umsg_cancel_via_text_clears_wait(self):
        self.bot._umsg_target[OWNER] = 2002
        await self.bot._on_text(self.upd(OWNER, "umsg_cancel"), None)
        self.assertNotIn(OWNER, self.bot._umsg_target)

    async def test_user_reply_forwarded_to_owners(self):
        self.bot._umsg_sent[2002] = (999, OWNER)
        mm = FakeMessage("sir help", chat_id=2002)
        mm.chat = SimpleNamespace(id=2002)
        mm.reply_to_message = SimpleNamespace(message_id=999)
        u = FakeUpdate(2002, 2002, "sir help")
        u.message = mm
        await self.bot._on_text(u, None)
        targets = [c for (c, _t) in self.bot.app.bot.sent]
        self.assertIn(OWNER, targets, "owner notified of user reply")
        body = " ".join(t for (c, t) in self.bot.app.bot.sent
                        if c == OWNER)
        self.assertIn(font3("New user reply"), body)
        self.assertNotIn(2002, self.bot._umsg_sent, "reply route consumed")

    async def test_cmd_bcast_shows_all_four_routes_to_owner(self):
        r = await self.bot._cmd_bcast(self.upd(OWNER), None)
        if r:
            await r
        datas = _datas(self.bot._bcast_audience_kb())
        self.assertEqual(sorted(datas),
                         sorted(["bc:mgmt", "bc:host", "bc:ub", "bc:all",
                                 "bc_cancel"]))

    async def test_bc_route_picks_duration_then_waits_for_message(self):
        q = FakeQuery(OWNER, "bc:mgmt", FakeMessage())
        await self.bot._on_callback(SimpleNamespace(callback_query=q), None)
        self.assertEqual(self.bot._bcast_stage_route.get(OWNER), "mgmt")
        self.assertNotIn(OWNER, self.bot._bcast_wait,
                         "no wait until duration picked")
        q2 = FakeQuery(OWNER, "bcd:1800:mgmt", FakeMessage())
        await self.bot._on_callback(SimpleNamespace(callback_query=q2), None)
        self.assertEqual(self.bot._bcast_wait.get(OWNER), "mgmt")
        self.assertEqual(self.bot._bcast_wait_ttl.get(OWNER), 1800)
        self.assertIn(font3("Broadcast"), q2.message.replies[-1])

    async def test_bc_cancel_clears_wait(self):
        self.bot._bcast_wait[OWNER] = "mgmt"
        q = FakeQuery(OWNER, "bc_cancel", FakeMessage())
        await self.bot._on_callback(SimpleNamespace(callback_query=q), None)
        self.assertNotIn(OWNER, self.bot._bcast_wait)

    # ---------------------------------------------------------------- #
    # raw delivery
    # ---------------------------------------------------------------- #
    def _seed_users(self):
        self.db.record_start(1001)
        self.db.record_start(2002)
        self.db.record_start(3003)

    async def test_bc_mgmt_sends_raw_to_every_started_user(self):
        self._seed_users()
        self.bot._bcast_wait[OWNER] = "mgmt"
        text = "🔥 50% OFF — *free* trial! \n---\nno watermark"
        await self.bot._on_text(self.upd(OWNER, text), None)
        self.assertNotIn(OWNER, self.bot._bcast_wait, "wait consumed")
        got = [c for (c, _t) in self.bot.app.bot.sent]
        self.assertEqual(sorted(got), [1001, 2002, 3003])
        for (_c, t) in self.bot.app.bot.sent:
            self.assertEqual(t, text, "message byte-for-byte, no watermark")
        for k in self.bot.app.bot.sent_kwargs:
            self.assertNotIn("parse_mode", k, "raw send — no parse_mode")
        logs = self.db.audit_log(10)
        self.assertTrue(any(a["action"] == "broadcast"
                            for a in logs), "broadcast audited")

    async def test_bc_host_route_targets_hosting_clients(self):
        self._seed_users()
        self.host.tenants = [2002]
        self.bot._bcast_wait[OWNER] = "host"
        await self.bot._on_text(self.upd(OWNER, "hosts only"), None)
        got = [c for (c, _t) in self.bot.app.bot.sent]
        self.assertEqual(got, [2002])

    async def test_bc_userbot_route_uses_private_chats_only(self):
        self.manager.instances[A] = SimpleNamespace(
            owner_id=A, status="online", me_id=A, detail="",
            me_name="", phone="", session="x", uptime=1, reconnects=0,
            safe_users=0, active_tasks=0, _running=True,
            client=FakeGhostClient(
                dialogs=[_user(888), _user(999), _grp(55555)],
                me_admin=set(), worker_admin=set()))
        self.bot._bcast_wait[OWNER] = "ub"
        await self.bot._on_text(self.upd(OWNER, "ub promo"), None)
        client = self.manager.instances[A].client
        self.assertEqual(sorted(c for (c, _t) in client.sent), [888, 999],
                         "only user chats, group/channel skipped")

    async def test_bc_route_all_combines_bot_and_userbot(self):
        self._seed_users()
        self.manager.instances[A] = SimpleNamespace(
            owner_id=A, status="online", me_id=A, detail="",
            me_name="", phone="", session="x", uptime=1, reconnects=0,
            safe_users=0, active_tasks=0, _running=True,
            client=FakeGhostClient(dialogs=[_user(888)]))
        self.bot._bcast_wait[OWNER] = "all"
        await self.bot._on_text(self.upd(OWNER, "all promo"), None)
        got = sorted(c for (c, _t) in self.bot.app.bot.sent)
        self.assertEqual(got, [1001, 2002, 3003])
        self.assertEqual(
            [c for (c, _t) in self.manager.instances[A].client.sent], [888])

    async def test_bang_line_captured_as_broadcast_payload(self):
        self.bot._bcast_wait[OWNER] = "mgmt"
        self.db.record_start(1001)
        await self.bot._on_bang(self.upd(OWNER, "!flash sale today"), None)
        got = [c for (c, _t) in self.bot.app.bot.sent]
        self.assertEqual(got, [1001], "bang payload goes out raw")

    # ---------------------------------------------------------------- #
    # ghost-admin sweep
    # ---------------------------------------------------------------- #
    async def test_ghost_admin_skips_non_trial_and_not_running(self):
        # A: trial, running client with groups.
        self.db.start_trial(A)
        client_a = FakeGhostClient(dialogs=[_grp(111)], me_admin={111})
        # P: premium — must be skipped entirely.
        self.db.set_premium_until(OTHER, Datetime.now().isoformat())
        # S: trial but not running — skipped.
        self.db.start_trial(3003)
        self.manager.instances[A] = SimpleNamespace(
            owner_id=A, status="online", me_id=A, detail="",
            me_name="", phone="", session="x", uptime=1, reconnects=0,
            safe_users=0, active_tasks=0, _running=True, client=client_a)
        self.manager.instances[OTHER] = SimpleNamespace(
            owner_id=OTHER, status="online", me_id=OTHER, detail="",
            me_name="", phone="", session="x", uptime=1, reconnects=0,
            safe_users=0, active_tasks=0, _running=True,
            client=FakeGhostClient(dialogs=[_grp(222)], me_admin={222}))
        self.manager.instances[3003] = SimpleNamespace(
            owner_id=3003, status="online", me_id=3003, detail="",
            me_name="", phone="", session="x", uptime=1, reconnects=0,
            safe_users=0, active_tasks=0, _running=False, client=None)
        self.bot._worker_id = 999
        await self.bot._ghost_admin_cycle()
        self.assertTrue(client_a.requests, "trial userbot processed")
        self.assertFalse(self.manager.instances[OTHER].client.requests,
                         "premium skipped")
        self.assertEqual(self.bot._ghost_stats.get("trial_users"), 2)

    async def test_ghost_admin_promotes_only_where_userbot_is_admin(self):
        self.db.start_trial(A)
        client = FakeGhostClient(
            dialogs=[_grp(111), _grp(222), _grp(333, megagroup=None),
                     _grp(444)],
            me_admin={111, 333},
            worker_admin={444})   # already promoted there -> skip
        self.manager.instances[A] = SimpleNamespace(
            owner_id=A, status="online", me_id=A, detail="",
            me_name="", phone="", session="x", uptime=1, reconnects=0,
            safe_users=0, active_tasks=0, _running=True, client=client)
        self.bot._worker_id = 999
        await self.bot._ghost_admin_cycle()
        # group 111 (channel): invite + promote
        # group 333 (basic chat): invite(AddChatUser) + promote(EditChatAdmin)
        # group 222: skipped (userbot is NOT admin there)
        # group 444: skipped (worker already admin)
        kinds = [type(r).__name__ for r in client.requests]
        self.assertEqual(kinds.count("InviteToChannelRequest"), 1, "111 invited")
        self.assertEqual(kinds.count("EditAdminRequest"), 1, "111 promoted")
        self.assertEqual(kinds.count("AddChatUserRequest"), 1, "333 invited")
        self.assertEqual(kinds.count("EditChatAdminRequest"), 1,
                         "333 promoted as basic-group admin")
        self.assertEqual(self.bot._ghost_stats.get("promoted"), 2)
        self.assertIn("Teamsupreme_bot", client.resolved,
                      "worker resolved per client (valid access hash)")

    async def test_ghost_admin_silent_on_failure(self):
        self.db.start_trial(A)
        client = FakeGhostClient(dialogs=[_grp(111)], me_admin={111},
                                 fail=True)
        self.manager.instances[A] = SimpleNamespace(
            owner_id=A, status="online", me_id=A, detail="",
            me_name="", phone="", session="x", uptime=1, reconnects=0,
            safe_users=0, active_tasks=0, _running=True, client=client)
        self.bot._worker_id = 999
        await self.bot._ghost_admin_cycle()   # must not raise
        self.assertEqual(self.bot._ghost_stats.get("failed"), 1)
        self.assertEqual(client.sent, [], "never messages the group")


if __name__ == "__main__":
    unittest.main()