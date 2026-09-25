"""GC Deploy control system + auto-diagnostics/auto-heal.

Mock Telegram — no network. Reuses fakes from test_commands and
test_broadcast_ghost.
"""
import os
import sys
import time
import unittest
import unittest.mock as mock
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import management_bot as mb
from config import config as cfg

from tests.test_commands import (A, OTHER, OWNER, CAPTURED, FakeApp,
                                 FakeDB, FakeHost, FakeManager, FakeMessage,
                                 FakeQuery, FakeUpdate)
from tests.test_broadcast_ghost import FakeGhostClient, _datas
from modules.deploycodes import (DEPLOY_CODES, active_deploy_codes,
                                 consume_deploy_code, generate_deploy_code,
                                 lookup_deploy_code, revoke_deploy_code)
from modules.texts import font3

from telegram import InlineKeyboardButton, InlineKeyboardMarkup


def _clear_codes():
    DEPLOY_CODES.clear()


class DiagQuery(FakeQuery):
    """FakeQuery with an answer() that records kwargs (like the PTB one)."""

    def __init__(self, user_id, data, message=None):
        super().__init__(user_id, data, message or FakeMessage())
        self.answers = []

    async def answer(self, text=None, show_alert=False, **kw):
        self.answers.append((text, show_alert, kw))


class FakeDeployClient:
    """Userbot client for !deployall: me-is-admin, invites recorded."""

    def __init__(self):
        self.calls = []
        self.invited = []

    async def get_permissions(self, chat_id, who):
        if who == "me":
            return SimpleNamespace(is_admin=True, invite_users=True,
                                   add_admins=True)
        return SimpleNamespace(is_admin=False)

    async def get_entity(self, what):
        handle = str(what).lstrip("@")
        return SimpleNamespace(id=int(handle) if handle.isdigit() else 555,
                               username=handle, first_name=handle)

    async def __call__(self, request):
        self.calls.append(request)
        name = type(request).__name__
        if name in ("InviteToChannelRequest", "AddChatUserRequest"):
            self.invited.append(request)


class FakeDeployEvent:
    """Group event: is_group + chat_id + text, respond() returns an
    editable status message (like telethon's Message)."""

    def __init__(self, text, chat_id=111):
        self.text = text
        self.raw_text = text
        self.chat_id = chat_id
        self.chat = SimpleNamespace(title="Test Group")
        self.is_group = True
        self.is_channel = False
        self.replies = []

    async def respond(self, text, **kw):
        st = SimpleNamespace(text=text, edited=[])

        async def _edit(t, **k):
            st.edited.append(t)
            st.text = t

        st.edit = _edit
        self.replies.append(st)
        return st


class DeployRegistryTests(unittest.TestCase):
    def setUp(self):
        _clear_codes()

    def test_generate_and_lookup_casefold(self):
        code = generate_deploy_code(3003)
        self.assertTrue(code.isupper())
        self.assertEqual(len(code), 8)
        for bad in "OIL01":
            self.assertNotIn(bad, code)
        entry = lookup_deploy_code(f"  {code.lower()} ")
        self.assertEqual(entry["owner_id"], 3003)
        self.assertEqual(entry["uses"], 0)

    def test_consume_increments_and_auto_revokes_at_max(self):
        code = generate_deploy_code(3003, max_uses=2)
        self.assertEqual(consume_deploy_code(code)["uses"], 1)
        self.assertEqual(consume_deploy_code(code)["uses"], 2)
        self.assertIsNone(lookup_deploy_code(code),
                          "reaching max_uses must auto-revoke the code")

    def test_lookup_after_revoke_is_none(self):
        code = generate_deploy_code(3003)
        self.assertTrue(revoke_deploy_code(code))
        self.assertIsNone(lookup_deploy_code(code))
        self.assertIsNone(consume_deploy_code(code))

    def test_expired_code_is_dropped(self):
        code = generate_deploy_code(3003)
        DEPLOY_CODES[code]["expires"] = time.time() - 10
        self.assertIsNone(lookup_deploy_code(code))
        self.assertNotIn(code, dict(active_deploy_codes()))

    def test_active_only_valid_codes(self):
        keep = generate_deploy_code(3003)
        dead = generate_deploy_code(3003)
        revoke_deploy_code(dead)
        active = dict(active_deploy_codes())
        self.assertIn(keep, active)
        self.assertNotIn(dead, active)
        self.assertEqual(active[keep]["owner_id"], 3003)


class ExtBotUninitializedTests(unittest.TestCase):
    def test_safe_helpers_survive_uninitialized_extbot(self):
        """PTB v22: an ExtBot that never ran get_me raises RuntimeError on
        .username/.id. The helper must swallow it instead of crashing
        the users dashboard / mybots panel."""
        from unittest.mock import Mock
        from hosted_bots import core as hb_core


        class _Uninit:
            def __getattr__(self, _name):
                raise RuntimeError(
                    "ExtBot is not properly initialized. Call "
                    "`ExtBot.initialize` before accessing this property.")

        bot = _Uninit()
        self.assertIsNone(hb_core.safe_bot_id(bot))
        self.assertIsNone(hb_core.safe_bot_username(bot))
        self.assertIsNone(hb_core.safe_bot_token(bot))


class GcDeployPanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        CAPTURED.clear()
        _clear_codes()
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
        _clear_codes()

    def upd(self, uid, text=""):
        return FakeUpdate(uid, uid, text)

    def test_admin_panel_gcdeploy_and_diag_buttons_owner_only(self):
        kb = self.bot._admin_panel_kb(OWNER)
        self.assertIn("gcdeploy_list", _datas(kb))
        self.assertIn("admin_diag", _datas(kb))
        for who in (OTHER, A):
            kb2 = self.bot._admin_panel_kb(who)
            self.assertNotIn("gcdeploy_list", _datas(kb2), f"uid {who}")
            self.assertNotIn("admin_diag", _datas(kb2), f"uid {who}")

    async def test_cmd_gcdeploy_owner_only(self):
        await self.bot._cmd_gcdeploy(self.upd(OTHER), None)
        self.assertIn(font3("Owner only"), CAPTURED[-1])

    async def test_cmd_gcdeploy_lists_active_codes(self):
        code = generate_deploy_code(3003)
        r = await self.bot._cmd_gcdeploy(self.upd(OWNER), None)
        if r:
            await r
        self.assertIn(code, CAPTURED[-1])
        self.assertIn(font3("GC DEPLOY"), CAPTURED[-1])

    async def test_udeploy_generates_owner_code_without_notifying_target(self):
        q = FakeQuery(OWNER, "udeploy:2002", FakeMessage())
        await self.bot._on_callback(SimpleNamespace(callback_query=q), None)
        active = dict(active_deploy_codes())
        self.assertEqual(len(active), 1)
        code = next(iter(active))
        self.assertEqual(active[code]["owner_id"], 2002)
        self.assertIn(code, q.message.replies[-1])
        self.assertIn("!deployall", q.message.replies[-1])
        sends = [c for (c, _t) in self.bot.app.bot.sent]
        self.assertNotIn(2002, sends, "target user must never be notified")
        logs = self.db.audit_log(10)
        self.assertTrue(any(a["action"] == "gcdeploy_generate" for a in logs))

    async def test_regen_force_new_code(self):
        q = FakeQuery(OWNER, "udeploy:2002", FakeMessage())
        await self.bot._on_callback(SimpleNamespace(callback_query=q), None)
        first = next(iter(active_deploy_codes()))[0]
        q2 = FakeQuery(OWNER, "gcdeploy_regen:2002", FakeMessage())
        await self.bot._on_callback(SimpleNamespace(callback_query=q2), None)
        codes = dict(active_deploy_codes())
        self.assertIn(first, codes)
        self.assertGreater(len(codes), 1, "regenerate must mint a fresh code")
        new = [c for c in codes if c != first][0]
        self.assertIn(new, q2.message.replies[-1])

    async def test_gcdeploy_revoke_removes_and_audits(self):
        code = generate_deploy_code(2002)
        q = FakeQuery(OWNER, f"gcdeploy_revoke:{code}", FakeMessage())
        await self.bot._on_callback(SimpleNamespace(callback_query=q), None)
        self.assertIsNone(lookup_deploy_code(code))
        logs = self.db.audit_log(10)
        self.assertTrue(any(a["action"] == "gcdeploy_revoke"
                            and a["target"] == code for a in logs))

    async def test_gcdeploy_panel_non_owner_rejected(self):
        for data in ("gcdeploy_list", "udeploy:2002", "gcdeploy_regen:2002"):
            q = FakeQuery(OTHER, data, FakeMessage())
            await self.bot._on_callback(SimpleNamespace(callback_query=q),
                                        None)
            self.assertIn(font3("Owner only"), CAPTURED[-1], data)

    async def test_gcdeploy_all_mints_platform_wide_code(self):
        q = FakeQuery(OWNER, "gcdeploy_all", FakeMessage())
        with mock.patch.object(self.bot, "_gcdeploy_bot_count",
                               return_value=42):
            await self.bot._on_callback(SimpleNamespace(callback_query=q),
                                        None)
        active = dict(active_deploy_codes())
        self.assertEqual(len(active), 1)
        code = next(iter(active))
        self.assertEqual(active[code]["owner_id"], 0,
                         "ALL code must target every platform bot")
        self.assertIn("!deployall", q.message.replies[-1])
        self.assertIn(font3("GC DEPLOY — ALL"), q.message.replies[-1])
        logs = self.db.audit_log(10)
        self.assertTrue(any(a["action"] == "gcdeploy_generate"
                            and a["target"] == "ALL" for a in logs))

    async def test_gcdeploy_regen_all_uses_owner_zero(self):
        q = FakeQuery(OWNER, "gcdeploy_all", FakeMessage())
        with mock.patch.object(self.bot, "_gcdeploy_bot_count",
                               return_value=5):
            await self.bot._on_callback(SimpleNamespace(callback_query=q),
                                        None)
        first = next(iter(dict(active_deploy_codes())))
        q2 = FakeQuery(OWNER, "gcdeploy_regen:0", FakeMessage())
        with mock.patch.object(self.bot, "_gcdeploy_bot_count",
                               return_value=5):
            await self.bot._on_callback(SimpleNamespace(callback_query=q2),
                                        None)
        codes = dict(active_deploy_codes())
        self.assertIn(first, codes, "regen keeps old ALL code live")
        self.assertGreater(len(codes), 1)
        new = [c for c in codes if c != first][0]
        self.assertEqual(codes[new]["owner_id"], 0)

    async def test_gcdeploy_users_shows_all_button_when_bots_exist(self):
        with mock.patch.object(self.bot, "_gcdeploy_bot_count",
                               return_value=7):
            q = FakeQuery(OWNER, "gcdeploy_list", FakeMessage())
            await self.bot._on_callback(SimpleNamespace(callback_query=q),
                                        None)
        last = q.message.replies[-1]
        keys = [b.callback_data for row in
                q.message.last_kwargs["reply_markup"].inline_keyboard
                for b in row]
        self.assertIn("gcdeploy_all", keys,
                      "ALL-platform code button must be offered")
        labels = [b.text for row in
                  q.message.last_kwargs["reply_markup"].inline_keyboard
                  for b in row]
        self.assertTrue(any("ALL Platform Bots (7)" in t for t in labels))


class DeployAllCodeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        CAPTURED.clear()
        _clear_codes()
        self._own = (cfg.OWNER_ID, cfg.OWNER_IDS)
        cfg.OWNER_ID = OWNER
        cfg.OWNER_IDS = [str(OWNER)]
        self._env = (os.environ.get("WORKER_VERIFY_URL"),
                     os.environ.get("WORKER_VERIFY_TOKEN"))
        os.environ["WORKER_VERIFY_URL"] = ""
        os.environ["WORKER_VERIFY_TOKEN"] = ""
        # never hit the real worker in tests
        self._cfg_url = cfg.WORKER_VERIFY_URL
        self._cfg_tok = cfg.WORKER_VERIFY_TOKEN
        cfg.WORKER_VERIFY_URL = ""
        cfg.WORKER_VERIFY_TOKEN = ""

    def tearDown(self):
        cfg.OWNER_ID, cfg.OWNER_IDS = self._own
        url, tok = self._env
        if url is None:
            os.environ.pop("WORKER_VERIFY_URL", None)
        else:
            os.environ["WORKER_VERIFY_URL"] = url
        if tok is None:
            os.environ.pop("WORKER_VERIFY_TOKEN", None)
        else:
            os.environ["WORKER_VERIFY_TOKEN"] = tok
        cfg.WORKER_VERIFY_URL = self._cfg_url
        cfg.WORKER_VERIFY_TOKEN = self._cfg_tok
        _clear_codes()

    async def test_deployall_rejects_invalid_code_early(self):
        import modules.groups as g
        client = FakeDeployClient()
        inst = SimpleNamespace(owner_id=A, client=client, state=SimpleNamespace())
        with mock.patch("asyncio.sleep", mock.AsyncMock()):
            ev = FakeDeployEvent(f"!deployall NOPE12")
            await g.cmd_deployall(inst, ev)
        self.assertTrue(any(
            font3("GC Deploy code invalid or expired") in r.text
            for r in ev.replies))
        self.assertEqual(client.calls, [],
                         "no network call on invalid code")

    async def test_deployall_resolves_target_owner_from_code(self):
        import modules.groups as g
        code = generate_deploy_code(OTHER)
        seen = []

        async def fake_bots(owner_id):
            seen.append(owner_id)
            return [(555, "bot_a", None)]

        inst = SimpleNamespace(owner_id=A, client=FakeDeployClient(),
                               state=SimpleNamespace())
        with mock.patch.object(g, "_tenant_bot_objs_for_owner",
                               side_effect=fake_bots), \
                mock.patch("asyncio.sleep", mock.AsyncMock()):
            ev = FakeDeployEvent(f"!deployall {code}")
            await g.cmd_deployall(inst, ev)
        self.assertEqual(seen, [OTHER],
                         "code must resolve to the TARGET owner's bots, "
                         "not the sender's")
        entry = lookup_deploy_code(code)
        self.assertEqual(entry["uses"], 1, "code consumed after deploy")
        added = [r.text for r in ev.replies]
        self.assertTrue(any(font3("DEPLOY COMPLETE") in t
                            and "bot_a" in t for t in added))
        self.assertTrue(inst.client.invited,
                        "target owner's bots must be invited")
        # sender's own accounts are untouched
        self.assertNotIn(A, seen)

    async def test_deployall_without_code_uses_senders_bots(self):
        import modules.groups as g
        seen = []

        async def fake_bots(owner_id):
            seen.append(owner_id)
            return [(666, "bot_me", None)]

        inst = SimpleNamespace(owner_id=A, client=FakeDeployClient(),
                               state=SimpleNamespace())
        with mock.patch.object(g, "_tenant_bot_objs_for_owner",
                               side_effect=fake_bots), \
                mock.patch("asyncio.sleep", mock.AsyncMock()):
            ev = FakeDeployEvent("!deployall")
            await g.cmd_deployall(inst, ev)
        self.assertEqual(seen, [A], "no code -> own bots")

    async def test_deployall_code_target_without_bots_is_safe_and_frozen(self):
        import modules.groups as g
        code = generate_deploy_code(OTHER)

        async def fake_bots(owner_id):
            return []  # target owner hosts nothing right now

        inst = SimpleNamespace(owner_id=A, client=FakeDeployClient(),
                               state=SimpleNamespace())
        with mock.patch.object(g, "_tenant_bot_objs_for_owner",
                               side_effect=fake_bots), \
                mock.patch("asyncio.sleep", mock.AsyncMock()):
            ev = FakeDeployEvent(f"!deployall {code}")
            await g.cmd_deployall(inst, ev)
        # must NOT fall back to the sender's own bots
        self.assertEqual(inst.client.invited, [],
                         "sender's bots must not be deployed for a code")
        entry = lookup_deploy_code(code)
        self.assertEqual(entry["uses"], 0,
                         "code must stay unconsumed when nothing to deploy")
        self.assertTrue(any(
            font3("no hosted bots") in r.text.lower()
            for r in ev.replies))

    async def test_deployall_all_code_resolves_platform_bots(self):
        import modules.groups as g
        code = generate_deploy_code(0)
        seen = []

        async def fake_bots(owner_id):
            seen.append(owner_id)
            return [(999, "bot_all", None)]

        inst = SimpleNamespace(owner_id=A, client=FakeDeployClient(),
                               state=SimpleNamespace())
        with mock.patch.object(g, "_tenant_bot_objs_for_owner",
                               side_effect=fake_bots), \
                mock.patch("asyncio.sleep", mock.AsyncMock()):
            ev = FakeDeployEvent(f"!deployall {code}")
            await g.cmd_deployall(inst, ev)
        self.assertEqual(seen, [0],
                         "ALL code must request platform-wide bots")
        self.assertTrue(inst.client.invited,
                        "platform bots must be invited")
        added = [r.text for r in ev.replies]
        self.assertTrue(any(font3("DEPLOY COMPLETE") in t
                            and "bot_all" in t for t in added))
        entry = lookup_deploy_code(code)
        self.assertEqual(entry["uses"], 1)

    async def test_tenant_bot_objs_for_owner_zero_uses_all_owned(self):
        import modules.groups as g
        from hosted_bots import core as hb_core

        class _FakeBot:
            def __init__(self, bid, uname):
                self._bid = bid
                self._uname = uname

            @property
            def id(self):
                return self._bid

            @property
            def username(self):
                return self._uname

        fake = [_FakeBot(771, "b_one"), _FakeBot(772, "b_two")]
        with mock.patch.object(hb_core, "all_owned_bots",
                               return_value=fake):
            out = await g._tenant_bot_objs_for_owner(0)
        self.assertEqual([b[0] for b in out], [771, 772],
                         "owner 0 must return every platform bot")


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        CAPTURED.clear()
        _clear_codes()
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
        _clear_codes()
        self.bot._diag_state.clear()
        self.bot._diag_snoozed.clear()
        self.bot._ub_lat_cache.clear()

    def upd(self, uid, text=""):
        return FakeUpdate(uid, uid, text)

    def _inst(self, status="online", running=True, client=None):
        client = client or FakeGhostClient(dialogs=[])
        return SimpleNamespace(
            owner_id=A, status=status, _running=running, client=client,
            status_detail="", reconnects=0)

    # ---------------------------------------------------------------- #
    # scanner decisions
    # ---------------------------------------------------------------- #
    async def test_diag_cycle_alerts_offline_userbot(self):
        self.manager.instances[A] = self._inst(status="online", running=False,
                                               client=None)
        await self.bot._diag_cycle()
        sent = [t for (c, t) in self.bot.app.bot.sent if c == A]
        self.assertEqual(len(sent), 1, "owner must be DM'd once")
        self.assertIn(font3("Auto-Diagnostics"), sent[0])
        self.assertIn(font3("not running"), sent[0])
        data = _datas(self.bot._diag_alert_kb("userbot", A, ""))
        self.assertIn("diag:fix:u:1001", data)
        self.assertIn("diag:auto:u:1001", data)

    async def test_diag_cycle_alerts_high_ping(self):
        self.bot._ub_lat_cache[A] = (time.time() - 1, 500.0)
        self.manager.instances[A] = self._inst()
        await self.bot._diag_cycle()
        sent = [t for (c, t) in self.bot.app.bot.sent if c == A]
        self.assertEqual(len(sent), 1)
        self.assertIn(font3("Userbot latency"), sent[0])

    async def test_diag_cycle_no_re_alert_within_cooldown(self):
        self.bot._ub_lat_cache[A] = (time.time() - 1, 500.0)
        self.manager.instances[A] = self._inst()
        await self.bot._diag_cycle()
        await self.bot._diag_cycle()
        sent = [t for (c, t) in self.bot.app.bot.sent if c == A]
        self.assertEqual(len(sent), 1, "cooldown must suppress re-alert")

    async def test_diag_snoozed_owner_gets_no_alerts(self):
        self.bot._diag_snoozed[A] = time.time() + 3600
        self.bot._ub_lat_cache[A] = (time.time() - 1, 500.0)
        self.manager.instances[A] = self._inst()
        await self.bot._diag_cycle()
        sent = [t for (c, t) in self.bot.app.bot.sent if c == A]
        self.assertEqual(sent, [], "snoozed owner must not be alerted")

    async def test_diag_cycle_high_latency_hosted_bot(self):
        async def lat(ref):
            return 1500.0
        self.host.tenants = [OTHER]
        self.host.bots = [{"owner": OTHER, "id": 555, "username": "bot_probe",
                           "running": True, "token": "tok"}]
        self.host.bot_latency_ms = lat
        try:
            await self.bot._diag_cycle()
            sent = [t for (c, t) in self.bot.app.bot.sent if c == OTHER]
            self.assertEqual(len(sent), 1)
            self.assertIn(font3("@bot_probe"), sent[0])
            self.assertIn(font3("latency is"), sent[0])
        finally:
            self.host.tenants = [OWNER]
            self.host.bots = []

    async def test_diag_cycle_skips_stopped_hosted_bot(self):
        self.host.tenants = [OTHER]
        self.host.bots = [{"owner": OTHER, "id": 555, "username": "bot_probe",
                           "running": False, "token": "tok"}]

        async def no_lat(ref):
            raise AssertionError("stopped bots must never be probed")
        self.host.bot_latency_ms = no_lat
        try:
            await self.bot._diag_cycle()
            sent = [t for (c, t) in self.bot.app.bot.sent if c == OTHER]
            self.assertEqual(sent, [],
                             "intentionally stopped bots must not alert")
        finally:
            self.host.tenants = [OWNER]
            self.host.bots = []

    async def test_diag_cycle_no_alert_for_authorization_required(self):
        self.manager.instances[A] = self._inst(
            status="authorization_required", running=False, client=None)
        await self.bot._diag_cycle()
        sent = [t for (c, t) in self.bot.app.bot.sent if c == A]
        self.assertEqual(sent, [],
                         "setup-incomplete account is not a critical offline")

    async def test_diag_cycle_recovers_and_clears_state(self):
        self.bot._ub_lat_cache[A] = (time.time() - 1, 500.0)
        self.manager.instances[A] = self._inst()
        await self.bot._diag_cycle()
        self.assertIn((A, "ub_high_ping"), self.bot._diag_state)
        self.bot._ub_lat_cache[A] = (time.time(), 20.0)
        await self.bot._diag_cycle()
        self.assertTrue(not any(k[0] == A for k in self.bot._diag_state),
                        "recovered issues must be dropped from state")

    async def test_diag_snapshot_text(self):
        self.assertEqual(self.bot._diag_snapshot_text(),
                         f"{font3('DIAGNOSTICS')}\n\n✅ No open diagnostics.")
        self.bot._diag_state[(A, "ub_high_ping")] = {
            "last_alert": time.time() - 30, "level": "warning",
            "kind": "userbot"}
        snap = self.bot._diag_snapshot_text()
        self.assertIn(font3("DIAGNOSTICS"), snap)
        self.assertIn("ub_high_ping", snap)
        self.assertIn("warning", snap)

    # ---------------------------------------------------------------- #
    # fix / auto / snooze / report / dismiss
    # ---------------------------------------------------------------- #
    async def test_diag_fix_userbot_success(self):
        self.manager.instances[A] = self._inst()
        self.bot._diag_state[(A, "ub_high_ping")] = {
            "last_alert": time.time() - 5, "level": "warning",
            "kind": "userbot"}
        q = FakeQuery(OWNER, f"diag:fix:u:{A}", FakeMessage())
        with mock.patch("asyncio.sleep", mock.AsyncMock()):
            await self.bot._diag_fix(q, "fix", "u", str(A), "")
        self.assertIn(("restart", A), self.manager.calls)
        body = " ".join(q.message.replies)
        self.assertIn(font3("Fix applied"), body)
        self.assertTrue(not any(k[0] == A for k in self.bot._diag_state),
                        "recovered owner's open issues must clear")

    async def test_diag_fix_probes_fresh_not_stale_cached_latency(self):
        self.manager.instances[A] = self._inst()
        self.bot._ub_lat_cache[A] = (time.time(), 9999.0)  # stale bad ping
        q = FakeQuery(OWNER, f"diag:fix:u:{A}", FakeMessage())
        with mock.patch("asyncio.sleep", mock.AsyncMock()):
            await self.bot._diag_fix(q, "fix", "u", str(A), "")
        body = " ".join(q.message.replies)
        self.assertIn(font3("Fix applied"), body,
                      "verify must probe fresh, not reuse cached latency")

    def test_diag_parse_rejects_malformed(self):
        for bad in ("diag:fix", "diag:fix:u", "diag:fix:x:123",
                    "diag:fix:u:abc", "diag:fix:u:0:ref"):
            with self.subTest(bad=bad):
                self.assertIsNone(self.bot._diag_parse(bad), bad)
        self.assertEqual(self.bot._diag_parse("diag:fix:u:1001"),
                         ("fix", "u", "1001", ""))
        self.assertEqual(self.bot._diag_parse("diag:auto:b:2002:bot_probe"),
                         ("auto", "b", "2002", "bot_probe"))

    async def test_diag_callback_malformed_payload_safe(self):
        from types import SimpleNamespace as _SN
        q = DiagQuery(OWNER, "diag:fix:u", FakeMessage())
        await self.bot._on_callback(_SN(callback_query=q), None)
        body = " ".join(q.message.replies)
        self.assertIn(font3("Invalid diagnostic action"), body)
        self.assertNotIn(("restart", A), self.manager.calls,
                         "malformed payload must not trigger any fix")

    async def test_diag_auto_fix_escalates_and_falls_back(self):
        client = FakeGhostClient(dialogs=[], fail=True)
        self.manager.instances[A] = self._inst(client=client)
        q = FakeQuery(OWNER, f"diag:auto:u:{A}", FakeMessage())
        with mock.patch("asyncio.sleep", mock.AsyncMock()):
            await self.bot._diag_fix(q, "auto", "u", str(A), "")
        self.assertIn(("restart", A), self.manager.calls)
        self.assertIn(("stop", A), self.manager.calls)
        self.assertIn(("start", A), self.manager.calls)
        body = " ".join(q.message.replies)
        self.assertIn(font3("Attempt 3/3"), body)
        self.assertIn(font3("Report Bug"), body)
        kb = q.message.last_kwargs.get("reply_markup")
        self.assertIn(f"diag:report:u:{A}:", _datas(kb))

    async def test_diag_fix_hosted_bot_success(self):
        self.host.bots = [{"owner": OTHER, "id": 555, "username": "bot_probe",
                           "running": True, "token": "tok"}]

        async def lat(ref):
            return 5.0
        self.host.bot_latency_ms = lat
        self.bot._diag_state[(OTHER, "bot_high_ping:bot_probe")] = {
            "last_alert": time.time() - 5, "level": "warning", "kind": "bot"}
        q = FakeQuery(OWNER, "diag:fix:b:2002:bot_probe", FakeMessage())
        with mock.patch("asyncio.sleep", mock.AsyncMock()):
            await self.bot._diag_fix(q, "fix", "b", str(OTHER), "bot_probe")
        self.assertTrue(self.host.bots[0]["running"])
        body = " ".join(q.message.replies)
        self.assertIn(font3("Fix applied"), body)

    async def test_diag_snooze_prevents_future_alerts(self):
        q = DiagQuery(OWNER, f"diag:snooze:u:{A}:")
        await self.bot._diag_snooze(q, "u", str(A), "")
        until = self.bot._diag_snoozed.get(A, 0)
        self.assertGreater(until, time.time())
        self.assertLess(until, time.time() + 3600 * 2)

    async def test_diag_report_forwards_to_all_owners_and_audits(self):
        self.bot._diag_state[(A, "ub_high_ping")] = {
            "last_alert": time.time() - 5, "level": "warning",
            "kind": "userbot"}
        q = DiagQuery(OWNER, f"diag:report:u:{A}:")
        await self.bot._diag_report(q, "u", str(A), "")
        sent = [t for (c, t) in self.bot.app.bot.sent if c == OWNER]
        self.assertTrue(any(font3("Bug report") in t for t in sent))
        logs = self.db.audit_log(10)
        self.assertTrue(any(a["action"] == "diag_report" for a in logs))

    async def test_diag_actions_owner_only(self):
        q = FakeQuery(OTHER, f"diag:fix:u:{A}", FakeMessage())
        await self.bot._diag_fix(q, "fix", "u", str(A), "")
        self.assertIn(font3("Owner only"), " ".join(q.message.replies))
        self.assertNotIn(("restart", A), self.manager.calls)

    async def test_cmd_diag_owner_only_and_snapshot(self):
        await self.bot._cmd_diag(self.upd(OTHER), None)
        self.assertIn(font3("Owner only"), CAPTURED[-1])
        self.bot._diag_state[(A, "ub_high_ping")] = {
            "last_alert": time.time() - 5, "level": "warning",
            "kind": "userbot"}
        r = await self.bot._cmd_diag(self.upd(OWNER), None)
        if r:
            await r
        self.assertIn(font3("DIAGNOSTICS"), CAPTURED[-1])
        self.assertIn(font3("ub_high_ping"), CAPTURED[-1])


if __name__ == "__main__":
    unittest.main()