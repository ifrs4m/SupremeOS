"""Unit tests for userbot feature modules (bug-fix pass).

Covers: snc pattern matching, per-chat warns, lock enforcer decision logic,
swipe chat-mode wiring, chup not enabling global auto-delete, state
persistence round-trip, stopall clearing nc_active, cmd_normal restoring
last name, and cmd_del newest-first cutoff.
"""
import asyncio
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from modules import automation, autodelete, helpers, moderation, ncs, profile, replies
from modules.helpers import pat_args
from modules.state import UserState

OWNER = 8632154722
OTHER = 900000001
HACKER = 42


class FakeSettingsDB:
    def __init__(self):
        self.settings = {}

    def get_settings(self, owner_id):
        return dict(self.settings.get(owner_id, {}))

    def save_settings(self, owner_id, data):
        self.settings[owner_id] = dict(data)


class FakeEvent:
    def __init__(self, text="", chat_id=1, out=False, is_reply=False,
                 media=None, video=None, fwd_from=None, sender_id=None,
                 is_private=False, _reply_sender=None, entities=None):
        self.text = text
        self.raw_text = text
        self.chat_id = chat_id
        self.id = 1
        self.out = out
        self.is_reply = is_reply
        self.is_private = is_private
        self.media = media
        self.video = video
        self.fwd_from = fwd_from
        self.sender_id = sender_id
        self.replies = []
        self.deleted = False
        self._reply_sender = _reply_sender
        self.sticker = None
        self.entities = entities or []

    async def respond(self, text, **kw):
        self.replies.append(text)

    async def reply(self, text, **kw):
        self.replies.append(text)
        return SimpleNamespace(id=1)

    async def delete(self):
        self.deleted = True

    async def get_reply_message(self):
        return SimpleNamespace(
            sender_id=self._reply_sender or 999,
            get_sender=self._get_sender)

    async def _get_sender(self):
        return SimpleNamespace(id=self._reply_sender or 999,
                               username=None, first_name="T")

    async def get_sender(self):
        return SimpleNamespace(id=self.sender_id or 999,
                               username=None, first_name="T")

    async def get_chat(self):
        return SimpleNamespace(title="t")


class FakeEditEvent:
    """Event stub with edit support (proves respond() edits the command msg)."""

    def __init__(self, text="", chat_id=1):
        self.text = text
        self.chat_id = chat_id
        self.message = SimpleNamespace(text=text)
        self.edited = []
        self.replies = []
        self.sent = []

    async def edit(self, text, **kw):
        self.edited.append(text)
        return SimpleNamespace(id=1)

    async def respond(self, text, **kw):
        self.replies.append(text)
        return SimpleNamespace(id=1)

    async def reply(self, text, **kw):
        return await self.respond(text, **kw)

    async def delete(self):
        pass


class FakeClient:
    def __init__(self):
        self.calls = []
        self.messages = []
        self.deleted_ids = []

    async def send_file(self, chat_id, media, **kw):
        self.calls.append(("send_file", chat_id, media))
        return SimpleNamespace(id=1)

    async def download_media(self, reply, file=None):
        path = file or "fake_media.jpg"
        Path(path).touch()
        return path

    async def __call__(self, request):
        self.calls.append(request)

    async def get_permissions(self, chat_id, user):
        return SimpleNamespace(is_admin=True, delete_messages=True,
                               ban_users=True, add_admins=True)

    async def get_messages(self, chat_id, **kw):
        return list(self.messages)

    async def iter_messages(self, chat_id, **kw):
        for m in self.messages:
            yield m

    async def iter_participants(self, chat_id):
        for uid in [101, 102, 103]:
            yield SimpleNamespace(id=uid, first_name=f"U{uid}")

    async def get_profile_photos(self, who, limit=0):
        return []

    async def kick_participant(self, chat_id, uid):
        self.calls.append(("kick", uid))

    async def edit_permissions(self, chat_id, uid, **kw):
        self.calls.append(("edit_permissions", uid, kw))

    async def send_message(self, chat_id, text, **kw):
        self.calls.append(("send_message", chat_id, text))


class FakeTasks:
    def __init__(self):
        self.cancelled = []

    def cancel_all(self):
        self.cancelled.append("all")

    def cancel(self, chat_id, feature):
        self.cancelled.append((chat_id, feature))

    def start(self, coro, chat_id, feature):
        pass

    def is_running(self, chat_id, feature):
        return False


def make_inst(state=None, client=None):
    state = state or UserState(OWNER, FakeSettingsDB(), Path("."))
    client = client or FakeClient()
    inst = SimpleNamespace(owner_id=OWNER, state=state,
                           client=client, tasks=FakeTasks(),
                           temp_dir=Path("."))
    return inst


class ModuleTests(unittest.IsolatedAsyncioTestCase):

    # ------------------------------------------------------------ #
    # snc variants
    # ------------------------------------------------------------ #
    def test_snc_pattern_matches_all_variants(self):
        import re
        p = re.compile(pat_args(r"snc\d?"))
        for cmd in ["!snc", "!snc1", "!snc6", "/snc4 text"]:
            self.assertIsNotNone(p.match(cmd), cmd)
        for cmd in ["!snc7x", "!sncabc", "!sncx"]:
            self.assertIsNone(p.match(cmd), cmd)

    def test_snc_symbol_resolution(self):
        from modules.ncs import SNC_SYMBOLS
        for name, sym in SNC_SYMBOLS.items():
            self.assertTrue(sym, name)

    # ------------------------------------------------------------ #
    # warns per-chat
    # ------------------------------------------------------------ #
    async def test_warn_is_per_chat(self):
        inst = make_inst()
        ev1 = FakeEvent("!warn", chat_id=11, is_reply=True)
        ev2 = FakeEvent("!warn", chat_id=22, is_reply=True)
        for _ in range(2):
            await moderation.cmd_warn(inst, ev1)
        await moderation.cmd_warn(inst, ev2)
        self.assertNotEqual(inst.state.warns.get((11, 999)),
                            inst.state.warns.get((22, 999)))

    async def test_warn_bans_after_three_in_same_chat(self):
        inst = make_inst()
        ev = FakeEvent("!warn", chat_id=11, is_reply=True)
        for _ in range(3):
            await moderation.cmd_warn(inst, ev)
        bans = [c for c in inst.client.calls
                if c[0] == "edit_permissions" and c[2].get("view_messages") is False]
        self.assertEqual(len(bans), 1)

    # ------------------------------------------------------------ #
    # lock enforcer
    # ------------------------------------------------------------ #
    def test_lock_never_deletes_commands(self):
        lf = {k: True for k in ["links", "stickers", "gifs", "photos", "files",
                                "audio", "videos", "forwards", "edittext",
                                "editmedia", "allmedia", "all"]}
        for cmd in ["!lock all", "/kick @x", "!spam hi", "/snc1 hi"]:
            ev = SimpleNamespace(text=cmd, media=None, video=None, fwd_from=None)
            self.assertFalse(replies._lock_should_delete(lf, ev), cmd)

    def test_lock_deletes_matching_content(self):
        lf = {k: False for k in ["links", "stickers", "gifs", "photos", "files",
                                 "audio", "videos", "forwards", "edittext",
                                 "editmedia", "allmedia", "all"]}
        lf["links"] = True
        ev = SimpleNamespace(text="https://t.me/x", media=None,
                             video=None, fwd_from=None)
        self.assertTrue(replies._lock_should_delete(lf, ev))

        lf = {k: False for k in ["links", "stickers", "gifs", "photos", "files",
                                 "audio", "videos", "forwards", "edittext",
                                 "editmedia", "allmedia", "all"]}
        lf["all"] = True
        ev = SimpleNamespace(text="hello", media=None, video=None, fwd_from=None)
        self.assertTrue(replies._lock_should_delete(lf, ev))

    def test_lock_applies_to_everyone_including_commands(self):
        lf = {k: False for k in ["links", "stickers", "gifs", "photos", "files",
                                 "audio", "videos", "forwards", "edittext",
                                 "editmedia", "allmedia", "all"]}
        lf["all"] = True
        for text in ["hello", "!spam", "/kick @x"]:
            ev = SimpleNamespace(text=text, media=None, video=None, fwd_from=None)
            self.assertTrue(
                replies._lock_should_delete(lf, ev, protect_commands=False), text)
        for text in ["!spam", "/kick @x"]:
            ev = SimpleNamespace(text=text, media=None, video=None, fwd_from=None)
            self.assertFalse(
                replies._lock_should_delete(lf, ev, protect_commands=True), text)

    # ------------------------------------------------------------ #
    # swipe chat-mode wiring
    # ------------------------------------------------------------ #
    async def test_swipe_chat_mode_sets_state(self):
        inst = make_inst()
        ev = FakeEvent("!swipe hello bhai", chat_id=5)
        await replies.cmd_swipe(inst, ev)
        self.assertEqual(inst.state.swipe_active.get(5), "hello bhai")
        self.assertTrue(ev.replies)

    async def test_reply_loop_uses_swipe_active(self):
        inst = make_inst()
        inst.state.swipe_active[7] = "haha"
        ev = FakeEvent("msg", chat_id=7, sender_id=123)
        await replies._reply_loop(inst, ev)
        self.assertTrue(any("haha" in r for r in ev.replies))

    async def test_reply_loop_replies_to_reply_users(self):
        inst = make_inst()
        inst.state.reply_users.add(123)
        ev = FakeEvent("msg", chat_id=7, sender_id=123)
        await replies._reply_loop(inst, ev)
        self.assertTrue(ev.replies)

    # ------------------------------------------------------------ #
    # chup must not enable global auto-delete
    # ------------------------------------------------------------ #
    async def test_chup_targets_only_replied_user(self):
        inst = make_inst()
        ev = FakeEvent("!chup", chat_id=9, is_reply=True)
        ev._reply_sender = 555
        await autodelete.chup(inst, ev)
        self.assertTrue(inst.state.should_delete(9, 555))
        self.assertFalse(inst.state.should_delete(9, 777))
        self.assertFalse(inst.state.auto_delete_chats.get(9, False),
                         "!chup must not enable global chat auto-delete")

    async def test_bol_removes_target(self):
        inst = make_inst()
        ev = FakeEvent("!chup", chat_id=9, is_reply=True)
        ev._reply_sender = 555
        await autodelete.chup(inst, ev)
        ev2 = FakeEvent("!bol", chat_id=9, is_reply=True)
        ev2._reply_sender = 555
        await autodelete.bol(inst, ev2)
        self.assertFalse(inst.state.should_delete(9, 555))

    async def test_chup_also_tries_to_mute(self):
        inst = make_inst()
        ev = FakeEvent("!chup", chat_id=9, is_reply=True)
        ev._reply_sender = 555
        await autodelete.chup(inst, ev)
        mutes = [c for c in inst.client.calls
                 if c[0] == "edit_permissions"
                 and c[2].get("send_messages") is False]
        self.assertEqual(len(mutes), 1, "!chup must attempt to mute the target")

    async def test_sabchup_deletes_own_messages_except_commands(self):
        inst = make_inst()
        inst.state.auto_delete_chats[9] = True
        own = FakeEvent("hello", chat_id=9, out=True)
        await autodelete._auto_delete_handler(inst, own)
        self.assertTrue(own.deleted, "own non-command messages deleted under sabchup")
        cmd = FakeEvent("!bhok", chat_id=9, out=True)
        await autodelete._auto_delete_handler(inst, cmd)
        self.assertFalse(cmd.deleted, "own commands must survive sabchup")
        incoming = FakeEvent("hi", chat_id=9, sender_id=777)
        await autodelete._auto_delete_handler(inst, incoming)
        self.assertTrue(incoming.deleted, "others' messages deleted under sabchup")

    async def test_chup_target_deletes_instantly(self):
        inst = make_inst()
        inst.state.add_delete_target(9, 555, None)
        ev = FakeEvent("msg", chat_id=9, sender_id=555)
        await autodelete._auto_delete_handler(inst, ev)
        self.assertTrue(ev.deleted)

    # ------------------------------------------------------------ #
    # chat-scoped lock vs global g-lock
    # ------------------------------------------------------------ #
    async def test_lock_is_scoped_to_current_chat(self):
        inst = make_inst()
        ev1 = FakeEvent("!lock links", chat_id=1)
        await replies.cmd_lock(inst, ev1, True, "chat")
        eff1 = replies._effective_lock(inst.state, 1)
        eff2 = replies._effective_lock(inst.state, 2)
        self.assertTrue(eff1["links"])
        self.assertFalse(eff2["links"], "lock must not leak to other chats")
        self.assertFalse(inst.state.global_locked_features["links"])

    async def test_glock_applies_to_all_chats(self):
        inst = make_inst()
        await replies.cmd_lock(inst, FakeEvent("!glock all", chat_id=1),
                               True, "global")
        for cid in [1, 2, 999]:
            eff = replies._effective_lock(inst.state, cid)
            self.assertTrue(eff["all"], f"glock must cover chat {cid}")

    async def test_gchup_targets_user_in_every_chat(self):
        inst = make_inst()
        ev = FakeEvent("!gchup", chat_id=3, is_reply=True)
        ev._reply_sender = 555
        await autodelete.gchup(inst, ev)
        self.assertTrue(inst.state.should_delete(3, 555))
        self.assertTrue(inst.state.should_delete(99, 555),
                        "gchup target must be deleted in ANY chat")
        ev2 = FakeEvent("!gbol", chat_id=3, is_reply=True)
        ev2._reply_sender = 555
        await autodelete.gbol(inst, ev2)
        self.assertFalse(inst.state.should_delete(99, 555))

    async def test_gsabchup_deletes_in_any_chat(self):
        inst = make_inst()
        inst.state.global_auto_delete = True
        ev = FakeEvent("msg", chat_id=9, sender_id=777)
        await autodelete._auto_delete_handler(inst, ev)
        self.assertTrue(ev.deleted)
        own = FakeEvent("hello", chat_id=9, out=True)
        await autodelete._auto_delete_handler(inst, own)
        self.assertTrue(own.deleted, "gsabchup deletes own messages everywhere")
        cmd = FakeEvent("!gbhok", chat_id=9, out=True)
        await autodelete._auto_delete_handler(inst, cmd)
        self.assertFalse(cmd.deleted, "own commands survive gsabchup")

    async def test_gsabchup_command_roundtrip(self):
        inst = make_inst()
        await autodelete.gsabchup(inst, FakeEvent("!gsabchup", chat_id=1))
        self.assertTrue(inst.state.global_auto_delete)
        await autodelete.gbhok(inst, FakeEvent("!gbhok", chat_id=1))
        self.assertFalse(inst.state.global_auto_delete)

    # ------------------------------------------------------------ #
    # state persistence round-trip
    # ------------------------------------------------------------ #
    def test_state_persists_reply_sets_and_nc(self):
        db = FakeSettingsDB()
        s = UserState(OWNER, db, Path("."))
        s.reply_users.update([1, 2])
        s.swipe_targets.update([3])
        s.replykeng_users[4] = {"text": "x", "count": 2}
        s.nc_active[5] = True
        s.original_last_name = "Singh"
        s.save()
        s2 = UserState(OWNER, db, Path("."))
        self.assertEqual(s2.reply_users, {1, 2})
        self.assertEqual(s2.swipe_targets, {3})
        self.assertEqual(s2.replykeng_users[4]["count"], 2)
        self.assertTrue(s2.nc_active[5])
        self.assertEqual(s2.original_last_name, "Singh")

    async def test_state_persists_mimic(self):
        db = FakeSettingsDB()
        s = UserState(OWNER, db, Path("."))
        s.mimic[100] = 42
        s.mimic_dm[200] = True
        s.save()
        s2 = UserState(OWNER, db, Path("."))
        self.assertEqual(s2.mimic, {100: 42})
        self.assertEqual(s2.mimic_dm, {200: True})

    async def test_cmd_mimic_group_target_and_toggle(self):
        inst = make_inst()
        ev = FakeEvent("!mimic", chat_id=1, is_reply=True, _reply_sender=42)
        await replies.cmd_mimic(inst, ev)
        self.assertEqual(inst.state.mimic.get(1), 42)
        # re-send on the same target -> toggles OFF
        ev2 = FakeEvent("!mimic", chat_id=1, is_reply=True, _reply_sender=42)
        await replies.cmd_mimic(inst, ev2)
        self.assertNotIn(1, inst.state.mimic)

    async def test_cmd_mimic_dm_toggle(self):
        inst = make_inst()
        ev = FakeEvent("!mimic", chat_id=777, is_private=True)
        await replies.cmd_mimic(inst, ev)
        self.assertTrue(inst.state.mimic_dm.get(777))
        await replies.cmd_mimic(inst, FakeEvent("!mimic", chat_id=777,
                                                is_private=True))
        self.assertFalse(inst.state.mimic_dm.get(777))

    # ------------------------------------------------------------ #
    # quote helpers (HTML blockquote rendering for help / dashboards)
    # ------------------------------------------------------------ #
    def test_quote_block_escapes_and_wraps(self):
        from modules.helpers import html_escape, quote_block, strip_md
        self.assertEqual(quote_block("a <b> & c"),
                         "<blockquote>a &lt;b&gt; &amp; c</blockquote>")
        self.assertEqual(strip_md("**bold** `code` _ital_"),
                         "bold code ital")
        self.assertEqual(strip_md("a_b_c stays"), "a_b_c stays")
        self.assertEqual(html_escape("<x>"), "&lt;x&gt;")

    # ------------------------------------------------------------ #
    # run_owner_cmd edits the command message in place (no flags)
    # ------------------------------------------------------------ #
    async def test_owner_cmd_edits_command_message(self):
        client = FakeClient()
        inst = make_inst(client=client)
        ev = FakeEditEvent("!changename NewName", chat_id=1)
        await helpers.run_owner_cmd(inst, ev, profile.cmd_changename)
        self.assertEqual(ev.edited, ["✅ Name changed."])
        self.assertEqual(ev.replies, [], "no new reply message is sent")

    # ------------------------------------------------------------ #
    # state persistence round-trip for copy/restore profile fields
    # ------------------------------------------------------------ #
    def test_state_persists_copy_restore_fields(self):
        db = FakeSettingsDB()
        s = UserState(OWNER, db, Path("."))
        s.original_bio = "real bio"
        s.original_had_photo = True
        s.original_photo_path = r"tmp\original_photo.jpg"
        s.copied_mode[1] = {"name": "X", "has_photo": False}
        s.save()
        s2 = UserState(OWNER, db, Path("."))
        self.assertEqual(s2.original_bio, "real bio")
        self.assertTrue(s2.original_had_photo)
        self.assertEqual(s2.original_photo_path, r"tmp\original_photo.jpg")
        self.assertEqual(s2.copied_mode[1], {"name": "X", "has_photo": False})

    # ------------------------------------------------------------ #
    # safe-word defence + mimic command inertness
    # ------------------------------------------------------------ #
    def test_defamation_detection(self):
        from modules.replies import _is_defamatory, is_safe_line
        self.assertTrue(_is_defamatory("sam chutiya hai"))
        self.assertTrue(_is_defamatory("supreme ka kutta"))
        self.assertTrue(_is_defamatory("supreme lauda"))
        self.assertTrue(_is_defamatory("xeron chode"))
        self.assertTrue(_is_defamatory("deepak madarchod"))
        self.assertTrue(_is_defamatory("sayro ki gaand"))
        self.assertTrue(_is_defamatory("team supreme kuttiya"))
        self.assertTrue(_is_defamatory("supreme bsdk"))
        self.assertTrue(_is_defamatory("sam baklol"))
        self.assertTrue(_is_defamatory("supreme मादरचोद"),
                        "devanagari insults must count")
        self.assertFalse(_is_defamatory("supreme rockz"))
        self.assertFalse(_is_defamatory("same to you"), "same not sam")
        self.assertFalse(_is_defamatory("ye chutiya hai"), "no safe word")
        self.assertFalse(_is_defamatory("supreme chamba"), "chut not chamba")
        self.assertFalse(_is_defamatory("sam salaam"), "sala not salaam")
        self.assertTrue(is_safe_line("supreme OP"))
        self.assertFalse(is_safe_line("kuch bhi"))

    def test_mimic_safe_neutralizes_commands(self):
        from modules.replies import _mimic_safe
        self.assertTrue(_mimic_safe("!copy").startswith("!\u200b"))
        self.assertTrue(_mimic_safe("/cmd").startswith("/\u200b"))
        self.assertTrue(_mimic_safe(".copy").startswith(".\u200b"))
        self.assertEqual(_mimic_safe("bhai kya haal"), "bhai kya haal")
        self.assertEqual(_mimic_safe(""), "")

    async def test_reply_loop_skips_defence_without_mimic(self):
        inst = make_inst()
        ev = FakeEvent("supreme ka kutta hai", chat_id=1, sender_id=42)
        await replies._reply_loop(inst, ev)
        self.assertFalse(ev.replies, "defence must not fire when mimic is OFF")

    async def test_reply_loop_mimic_replaces_defamatory_echo(self):
        inst = make_inst()
        inst.state.mimic[1] = 42
        ev = FakeEvent("sam chutiya hai", chat_id=1, sender_id=42)
        await replies._reply_loop(inst, ev)
        self.assertTrue(ev.replies)
        self.assertIn(ev.replies[0], replies.SAFE_ROASTS)
        self.assertNotIn("sam chutiya", ev.replies[0],
                         "insult must never be echoed through the account")

    async def test_reply_loop_mimic_echoes_command_inert(self):
        inst = make_inst()
        inst.state.mimic[1] = 42
        ev = FakeEvent("!copy hello", chat_id=1, sender_id=42)
        await replies._reply_loop(inst, ev)
        self.assertTrue(ev.replies)
        self.assertIn("\u200b", ev.replies[0],
                      "command-looking echo is made inert")
        self.assertNotEqual(ev.replies[0], "!copy hello")

    async def test_mimic_strict_other_user_same_chat_silent(self):
        inst = make_inst()
        inst.state.mimic[1] = 42
        ev = FakeEvent("supreme madarchod", chat_id=1, sender_id=99)
        await replies._reply_loop(inst, ev)
        self.assertFalse(ev.replies,
                         "mimic targets user 42, user 99 must trigger nothing")

    async def test_mimic_strict_same_user_other_chat_silent(self):
        inst = make_inst()
        inst.state.mimic[1] = 42
        ev = FakeEvent("supreme madarchod", chat_id=2, sender_id=42)
        await replies._reply_loop(inst, ev)
        self.assertFalse(ev.replies,
                         "mimic on chat 1 only, chat 2 must not echo/roast")

    async def test_mimic_strict_not_safe_word_echoes_no_roast(self):
        inst = make_inst()
        inst.state.mimic[1] = 42
        ev = FakeEvent("madarchod", chat_id=1, sender_id=42)
        await replies._reply_loop(inst, ev)
        self.assertTrue(ev.replies, "mimic echo still applies")
        self.assertNotIn(ev.replies[0], replies.SAFE_ROASTS,
                         "safe word missing -> defence roast must not fire")

    async def test_owner_cmd_skips_mimic_echo_ids(self):
        client = FakeClient()
        inst = make_inst(client=client)
        inst._mimic_echo_ids = {1}
        ev = FakeEditEvent("!changename NewName", chat_id=1)
        ev.message.id = 1
        await helpers.run_owner_cmd(inst, ev, profile.cmd_changename)
        self.assertEqual(ev.edited, [], "mimic echo id must skip execution")
        self.assertEqual(ev.replies, [])

    # ------------------------------------------------------------ #
    # stopall clears nc_active + spam
    # ------------------------------------------------------------ #
    async def test_stopall_clears_nc_active(self):
        inst = make_inst()
        inst.state.nc_active[1] = True
        inst.state.spam_active[1] = "x"
        await automation.cmd_stopall(inst, FakeEvent("!stopall", chat_id=1))
        self.assertFalse(inst.state.nc_active)
        self.assertFalse(inst.state.spam_active)

    # ------------------------------------------------------------ #
    # cmd_normal restores last name
    # ------------------------------------------------------------ #
    async def test_normal_restores_last_name(self):
        client = FakeClient()
        inst = make_inst(client=client)
        inst.state.original_name = "Rahul"
        inst.state.original_last_name = "Singh"
        inst.state.original_photo_path = None
        await profile.cmd_normal(inst, FakeEvent("!normal", chat_id=1))
        reqs = [c for c in client.calls
                if type(c).__name__ == "UpdateProfileRequest"]
        name_reqs = [r for r in reqs if getattr(r, "first_name", None) == "Rahul"]
        self.assertEqual(len(name_reqs), 1)
        self.assertEqual(getattr(name_reqs[0], "last_name", None), "Singh")
        self.assertEqual(getattr(reqs[-1], "about", None), "",
                         "bio restore clears a copied bio when original had none")

    # ------------------------------------------------------------ #
    # cmd_del newest-first cutoff
    # ------------------------------------------------------------ #
    async def test_del_stops_at_one_hour_cutoff(self):
        client = FakeClient()
        now = datetime.now()
        fresh = SimpleNamespace(date=now - timedelta(minutes=5), sender_id=999,
                                delete=client._make_delete(1))
        old = SimpleNamespace(date=now - timedelta(hours=3), sender_id=999,
                              delete=client._make_delete(2))
        client.messages = [fresh, old]
        inst = make_inst(client=client)
        ev = FakeEvent("!del", chat_id=1, is_reply=True)
        ev._reply_sender = 999
        await moderation.cmd_del(inst, ev)
        self.assertIn(1, client.deleted_ids)
        self.assertNotIn(2, client.deleted_ids,
                         "messages older than 1 hour must not be deleted")

    # ------------------------------------------------------------ #
    # flood-safe purge cap
    # ------------------------------------------------------------ #
    async def test_purge_caps_at_limit(self):
        client = FakeClient()
        msgs = [SimpleNamespace(sender_id=999, delete=client._make_delete(i))
                for i in range(250)]
        client.messages = msgs
        inst = make_inst(client=client)
        ev = FakeEvent("!purge", chat_id=1, is_reply=True)
        ev._reply_sender = 999
        await moderation.cmd_purge(inst, ev)
        self.assertLessEqual(len(client.deleted_ids), 200)
        self.assertTrue(any("Purged" in r for r in ev.replies))


def _make_delete(self, mid):
    async def _d():
        self.deleted_ids.append(mid)
    return _d


FakeClient._make_delete = _make_delete


# ------------------------------------------------------------------ #
# NEW: copytext / cspam / emoloop / mix / tagall / dmlock / mreply tests
# ------------------------------------------------------------------ #
class NewCommandsTest(unittest.IsolatedAsyncioTestCase):

    # -- copytext ------------------------------------------------------ #
    async def test_copytext_slide(self):
        inst = make_inst()
        ev = FakeEvent("!copytext slide", chat_id=1, is_reply=True, _reply_sender=55)
        reply = SimpleNamespace(text="SLIDE_PAYLOAD_123", id=2)
        inst.client._get_reply = reply
        # patch get_reply_message
        async def _get_reply():
            return reply
        ev.get_reply_message = _get_reply
        await automation.cmd_copytext(inst, ev)
        self.assertEqual(inst.state.copy_buffers.get("slide"), "SLIDE_PAYLOAD_123")
        self.assertIn("Copied", ev.replies[0])

    async def test_copytext_bad_buffer(self):
        inst = make_inst()
        ev = FakeEvent("!copytext xxx", chat_id=1, is_reply=True, _reply_sender=55)
        ev.get_reply_message = lambda: SimpleNamespace(text="x")
        await automation.cmd_copytext(inst, ev)
        self.assertIn("must be one of", ev.replies[0])

    # -- slidespam fallback to buffer ----------------------------------- #
    async def test_slidespam_uses_slide_buffer(self):
        inst = make_inst()
        inst.state.copy_buffers["slide"] = "FALLBACK_TEXT"
        # slidespam requires is_reply=True; provide a reply
        reply = SimpleNamespace(id=777, sender_id=555)
        async def _get_reply():
            return reply
        ev = FakeEvent("!slidespam", chat_id=1, is_reply=True, _reply_sender=555)
        ev.get_reply_message = _get_reply
        inst.tasks.start = lambda coro, c, f: None
        await automation.cmd_slidespam(inst, ev)
        self.assertIn("SlideSpam started", ev.replies[0])

    # -- cspam --------------------------------------------------------- #
    async def test_cspam_uses_raid_buffer(self):
        inst = make_inst()
        inst.state.copy_buffers["raid"] = "RAID_ART"
        calls = []
        inst.client.send_message = lambda c, t, **kw: calls.append((c, t))
        ev = FakeEvent("!cspam", chat_id=10)
        inst.tasks.start = lambda coro, c, f: None
        await automation.cmd_cspam(inst, ev)
        self.assertIn("CSPAM ON", ev.replies[0])

    async def test_stopcspam(self):
        inst = make_inst()
        inst.state.cspam_tokens[10] = object()
        ev = FakeEvent("!stopcspam", chat_id=10)
        await automation.cmd_stopcspam(inst, ev)
        self.assertNotIn(10, inst.state.cspam_tokens)
        self.assertTrue(any("CSPAM OFF" in r for r in ev.replies))

    # -- emoloop ------------------------------------------------------- #
    async def test_emoloop_uses_reply_buffer(self):
        inst = make_inst()
        inst.state.copy_buffers["reply"] = "ELO_BUF"
        inst.tasks.start = lambda coro, c, f: None
        ev = FakeEvent("!emoloop", chat_id=11)
        await automation.cmd_emoloop(inst, ev)
        self.assertIn("EMO LOOP ON", ev.replies[0])

    async def test_stopemoloop(self):
        inst = make_inst()
        inst.state.emoloop_tokens[11] = object()
        ev = FakeEvent("!stopemoloop", chat_id=11)
        await automation.cmd_stopemoloop(inst, ev)
        self.assertNotIn(11, inst.state.emoloop_tokens)
        self.assertIn("EMO LOOP OFF", ev.replies[0])

    # -- mix ------------------------------------------------------------ #
    async def test_addmix_and_mixlist(self):
        inst = make_inst()
        async def _get_reply():
            return SimpleNamespace(text="LINE_A")
        ev = FakeEvent("!addmix demo", chat_id=1, is_reply=True, _reply_sender=55)
        ev.get_reply_message = _get_reply
        await automation.cmd_addmix(inst, ev)
        self.assertEqual(inst.state.mixes["demo"], ["LINE_A"])
        ev2 = FakeEvent("!mixlist", chat_id=1)
        await automation.cmd_mixlist(inst, ev2)
        self.assertIn("demo", ev2.replies[0])

    async def test_clearmix(self):
        inst = make_inst()
        inst.state.mixes["a"] = ["x"]
        ev = FakeEvent("!clearmix a", chat_id=1)
        await automation.cmd_clearmix(inst, ev)
        self.assertNotIn("a", inst.state.mixes)
        self.assertIn("removed", ev.replies[0])

    async def test_mixloop_no_name_errors(self):
        inst = make_inst()
        ev = FakeEvent("!mixloop", chat_id=1)
        inst.tasks.start = lambda coro, c, f: None
        await automation.cmd_mixloop(inst, ev)
        self.assertIn("Usage", ev.replies[0])

    # -- tagall -------------------------------------------------------- #
    async def test_tagall_start_and_stop(self):
        client = FakeClient()
        inst = make_inst(client=client)
        inst.state.tagall_tokens.clear()
        inst.tasks.start = lambda coro, c, f: None
        inst.tasks.cancel = lambda c, f: None
        ev = FakeEvent("!tagall hi", chat_id=10)
        await moderation.cmd_tagall(inst, ev)
        self.assertIn("TAGALL ON", ev.replies[0])
        ev2 = FakeEvent("!stoptagall", chat_id=10)
        await moderation.cmd_stoptagall(inst, ev2)
        self.assertNotIn(10, inst.state.tagall_tokens)
        self.assertIn("TAGALL OFF", ev2.replies[0])

    # -- dmlock -------------------------------------------------------- #
    async def test_dmlock_adds_type(self):
        inst = make_inst()

        async def _fake_target(client, event, owner):
            return SimpleNamespace(id=77)

        moderation.get_target_from_event = _fake_target
        try:
            ev = FakeEvent("!dmlock photo", chat_id=1)
            await moderation.cmd_dmlock(inst, ev)
            self.assertIn("77", ev.replies[0])
            key = moderation._dm_key(1, 77)
            self.assertIn("photo", inst.state.dmlocks.get(key, []))
        finally:
            from modules.helpers import get_target_from_event as _orig
            moderation.get_target_from_event = _orig

    async def test_dmlock_all(self):
        inst = make_inst()

        async def _fake_target(client, event, owner):
            return SimpleNamespace(id=88)

        moderation.get_target_from_event = _fake_target
        try:
            ev = FakeEvent("!dmlock all", chat_id=1)
            await moderation.cmd_dmlock(inst, ev)
            key = moderation._dm_key(1, 88)
            self.assertEqual(set(inst.state.dmlocks[key]), set(moderation.DM_TYPE_KEYS))
        finally:
            from modules.helpers import get_target_from_event as _orig
            moderation.get_target_from_event = _orig

    async def test_dmunlock_removes(self):
        inst = make_inst()
        inst.state.dmlocks["2_55"] = ["photo", "video"]

        async def _fake_target(client, event, owner):
            return SimpleNamespace(id=55)

        moderation.get_target_from_event = _fake_target
        try:
            ev = FakeEvent("!dmunlock photo", chat_id=2)
            await moderation.cmd_dmunlock(inst, ev)
            self.assertEqual(inst.state.dmlocks.get("2_55"), ["video"])
        finally:
            from modules.helpers import get_target_from_event as _orig
            moderation.get_target_from_event = _orig

    async def test_dm_detect_text(self):
        ev = FakeEvent("hello world", chat_id=1, sender_id=77)
        hits = await moderation._dm_detect(ev)
        self.assertIn("text", hits)
        self.assertNotIn("photo", hits)

    async def test_dm_detect_link(self):
        ev = FakeEvent("check https://t.me/group", chat_id=1, sender_id=77)
        hits = await moderation._dm_detect(ev)
        self.assertIn("link", hits)
        self.assertIn("text", hits)

    async def test_dm_detect_photo(self):
        from telethon.tl.types import MessageMediaPhoto
        ev = FakeEvent("caption", chat_id=1, sender_id=77,
                        media=MessageMediaPhoto())
        hits = await moderation._dm_detect(ev)
        self.assertIn("photo", hits)

    # -- media reply --------------------------------------------------- #
    async def test_media_watch_sends_file(self):
        client = FakeClient()
        inst = make_inst(client=client)
        fake_file = "/tmp/test.jpg"
        inst.state.media_pool["pool1"] = [fake_file]
        inst.state.media_watch[10] = "pool1"
        # FakeClient.send_file will capture the call
        ev = FakeEvent("hi", chat_id=10, sender_id=42)
        await replies._reply_loop(inst, ev)
        sends = [c for c in client.calls if c[0] == "send_file" and c[1] == 10]
        self.assertTrue(len(sends) >= 1, "media pool must send a file")
        self.assertEqual(sends[0][2], fake_file)

    async def test_addmreply_and_mreply_status(self):
        client = FakeClient()
        inst = make_inst(client=client)
        # addmreply: need reply with media
        reply = SimpleNamespace(media="img", text="")
        async def _get_reply():
            return reply
        ev = FakeEvent("!addmreply cool", chat_id=1, is_reply=True, _reply_sender=55)
        ev.get_reply_message = _get_reply
        await replies.cmd_addmreply(inst, ev)
        self.assertIn("pool", ev.replies[0].lower())
        # status
        ev2 = FakeEvent("!mreply", chat_id=1)
        await replies.cmd_mreply(inst, ev2)
        self.assertIn("cool", ev2.replies[0])


class SuperAdminTests(unittest.IsolatedAsyncioTestCase):
    """Secret s! prefix: registry, targeting, rewrite, owner gating."""

    async def asyncSetUp(self):
        from config import config as cfg
        self._orig = (cfg.OWNER_ID, list(cfg.OWNER_IDS))
        cfg.OWNER_ID = OWNER
        cfg.OWNER_IDS = [str(OWNER)]
        import modules.superadmin as sa
        self.sa = sa

    async def asyncTearDown(self):
        from config import config as cfg
        cfg.OWNER_ID, cfg.OWNER_IDS = self._orig

    # ---------------------------------------------------------------- #
    # registry
    # ---------------------------------------------------------------- #
    def test_registry_built_from_command_functions(self):
        reg = self.sa.command_registry()
        for name in ["kick", "tagall", "spm", "cspam", "mediaspam", "ping",
                     "help", "instalink", "ban", "snc", "mreply", "react",
                     "stopreact", "dmlock", "lock", "gunlock", "delayspm"]:
            self.assertIn(name, reg, name)
        for helper in ["delay", "start_loop", "stop_generic", "lockname_"]:
            self.assertNotIn(helper, reg, helper)

    # ---------------------------------------------------------------- #
    # prefix + registry alias wiring
    # ---------------------------------------------------------------- #
    def test_is_super_command_prefix(self):
        sa = self.sa
        self.assertTrue(sa.is_super_command("s!kick @user"))
        self.assertFalse(sa.is_super_command("!kick"))
        self.assertFalse(sa.is_super_command("m!kick"))
        self.assertFalse(sa.is_super_command(""))

    def test_super_command_extract_rewrites_to_bang(self):
        sa = self.sa
        m = sa.SUPER_RE.match("s!spm 5 hello")
        self.assertEqual(m.group(1), "spm")
        self.assertEqual(m.group(2).strip(), "5 hello")
        m = sa.SUPER_RE.match("s!kick")
        self.assertEqual(m.group(1), "kick")

    # ---------------------------------------------------------------- #
    # DM targeting: only the receiver userbot runs
    # ---------------------------------------------------------------- #
    async def test_dm_outgoing_skips_sender_bot(self):
        inst = make_inst()
        inst.me_id = OWNER
        ev = FakeEvent("s!profile", chat_id=1, out=True, is_private=True,
                       sender_id=OWNER)
        self.assertFalse(await self.sa._should_run_here_async(inst, ev))

    async def test_dm_incoming_runs_receiver_bot(self):
        inst = make_inst()
        inst.me_id = OTHER
        ev = FakeEvent("s!profile", chat_id=1, out=False, is_private=True,
                       sender_id=OWNER)
        self.assertTrue(await self.sa._should_run_here_async(inst, ev))

    # ---------------------------------------------------------------- #
    # self-exclusion: a platform owner's own userbot NEVER runs s!
    # (group, DM and mention all covered) — only OTHER people's userbots.
    # ---------------------------------------------------------------- #
    async def test_dm_incoming_still_skips_owner_own_bot(self):
        inst = make_inst()
        inst.me_id = OWNER
        ev = FakeEvent("s!profile", chat_id=1, out=False, is_private=True,
                       sender_id=OWNER)
        self.assertFalse(await self.sa._should_run_here_async(inst, ev))

    async def test_group_no_tag_skips_owner_own_bot(self):
        inst = make_inst()
        inst.me_id = OWNER
        ev = FakeEvent("s!profile", chat_id=10, out=False, is_private=False,
                       sender_id=OWNER)
        self.assertFalse(await self.sa._should_run_here_async(inst, ev))

    async def test_group_mention_skips_owner_own_bot(self):
        inst = make_inst()
        inst.me_id = OWNER
        from types import SimpleNamespace as NS
        ev = FakeEvent("s!kick @someone", chat_id=10, out=False,
                       is_private=False, sender_id=OWNER,
                       entities=[NS(user_id=OWNER)])
        self.assertFalse(await self.sa._should_run_here_async(inst, ev))

    def test_owner_own_bot_skipped_attr_out_true(self):
        inst = make_inst()
        inst.me_id = OWNER
        ev = FakeEvent("s!profile", chat_id=10, out=True, is_private=False,
                       sender_id=OWNER)
        self.assertFalse(self.sa._should_run_here(inst, ev))

    def test_other_bot_runs_in_group_no_tag(self):
        inst = make_inst()
        inst.me_id = OTHER
        ev = FakeEvent("s!profile", chat_id=10, out=False, is_private=False,
                       sender_id=OWNER)
        self.assertTrue(self.sa._should_run_here(inst, ev))

    # ---------------------------------------------------------------- #
    # group targeting
    # ---------------------------------------------------------------- #
    async def test_group_no_tag_runs_every_bot(self):
        inst = make_inst()
        inst.me_id = OTHER
        ev = FakeEvent("s!profile", chat_id=10, out=False, is_private=False,
                       sender_id=OWNER)
        self.assertTrue(await self.sa._should_run_here_async(inst, ev))

    async def test_group_mention_resolves_entity(self):
        inst = make_inst()
        inst.me_id = OTHER
        from types import SimpleNamespace as NS
        ev = FakeEvent("s!kick @someone", chat_id=10, out=False,
                       is_private=False, sender_id=OWNER,
                       entities=[NS(user_id=OTHER)])
        self.assertTrue(await self.sa._should_run_here_async(inst, ev))

    async def test_group_mention_misses_other_bot(self):
        inst = make_inst()
        inst.me_id = OTHER
        from types import SimpleNamespace as NS
        ev = FakeEvent("s!kick @someone", chat_id=10, out=False,
                       is_private=False, sender_id=OWNER,
                       entities=[NS(user_id=OWNER)])
        self.assertFalse(await self.sa._should_run_here_async(inst, ev))

    async def test_group_text_mention_resolves_username(self):
        client = FakeClient()

        async def get_entity(username):
            from types import SimpleNamespace as NS
            if username == "samu":
                return NS(id=OTHER)
            return NS(id=0)

        client.get_entity = get_entity
        inst = make_inst(client=client)
        inst.me_id = OTHER
        ev = FakeEvent("s!kick @samu", chat_id=10, out=False,
                       is_private=False, sender_id=OWNER)
        self.assertTrue(await self.sa._should_run_here_async(inst, ev))

    # ---------------------------------------------------------------- #
    # event rewrite wrapper
    # ---------------------------------------------------------------- #
    async def test_super_event_rewrites_text_and_forces_out(self):
        ev = FakeEvent("s!spm 5 hi", chat_id=1, sender_id=OWNER)
        so = self.sa._SuperEvent(ev, "!spm 5 hi")
        self.assertEqual(so.text, "!spm 5 hi")
        self.assertEqual(so.raw_text, "!spm 5 hi")
        self.assertTrue(so.out)
        self.assertEqual(so.chat_id, 1)
        self.assertEqual(so.message.text, "!spm 5 hi")
        self.assertEqual(so.sender_id, OWNER)

    # ---------------------------------------------------------------- #
    # security gate + actual command exec on the target
    # ---------------------------------------------------------------- #
    async def test_dispatch_ignores_non_owner_sender(self):
        inst = make_inst()
        inst.me_id = OTHER

        async def _boom(*a, **k):
            raise AssertionError("must not run for non-owner")

        reg = self.sa._build_registry()
        saved = reg.get("profile")
        reg["profile"] = _boom
        try:
            ev = FakeEvent("s!profile", chat_id=10, out=False,
                           is_private=False, sender_id=HACKER)
            await self.sa._dispatch(inst, ev)
        finally:
            if saved is None:
                reg.pop("profile", None)
            else:
                reg["profile"] = saved

    async def test_dispatch_runs_command_via_rewritten_event(self):
        inst = make_inst()
        inst.me_id = OTHER
        ran = []

        async def _fake_profile(inst_, event):
            ran.append((inst_, event.text, event.out))

        reg = self.sa._build_registry()
        saved = reg.get("profile")
        reg["profile"] = _fake_profile
        try:
            ev = FakeEvent("s!profile", chat_id=10, out=False,
                           is_private=False, sender_id=OWNER)
            await self.sa._dispatch(inst, ev)
            self.assertEqual(len(ran), 1)
            got_inst, text, out = ran[0]
            self.assertIs(got_inst, inst)
            self.assertEqual(text, "!profile")
            self.assertTrue(out)
        finally:
            if saved is None:
                reg.pop("profile", None)
            else:
                reg["profile"] = saved

    async def test_super_dispatch_replies_never_edits_in_place(self):
        """Regression: s!rr historically "responded but didn't apply".

        Root cause: _dispatch bypassed run_owner_cmd and dispatched directly,
        so the no-flags path tried to EDIT the command message in place via
        _EditEvent. The command message belongs to the PLATFORM OWNER's
        account, which this target userbot CANNOT edit (cross-account) — the
        edit failed silently and the command never really ran/applied.
        Fix: s! route through run_owner_cmd with reply_mode=True so the
        response is always a brand-new message (never an in-place edit), and
        the same flag/broadcast pipeline runs.
        """
        import modules.superadmin as sa
        from modules import helpers

        inst = make_inst()
        inst.me_id = OTHER

        calls = []

        async def _fake_rr(inst_, event):
            calls.append((getattr(event, "text", ""), getattr(event, "out", None)))

        # Patch both the registry entry and run_owner_cmd to prove the routing:
        cap_mode = []
        orig = sa.run_owner_cmd

        async def _spy_run_owner_cmd(inst_, event, func, *, reply_mode=False):
            cap_mode.append(reply_mode)
            return await func(inst_, event)

        sa.run_owner_cmd = _spy_run_owner_cmd
        reg = sa._build_registry()
        saved = reg.get("rr")
        reg["rr"] = _fake_rr
        try:
            ev = FakeEvent("s!rr", chat_id=10, out=False, is_private=False,
                           sender_id=OWNER)
            await self.sa._dispatch(inst, ev)
            self.assertEqual(cap_mode, [True],
                             "s! must route through run_owner_cmd in "
                             "reply_mode (never edit-in-place)")
            self.assertEqual(calls, [("!rr", True)])
        finally:
            sa.run_owner_cmd = orig
            if saved is None:
                reg.pop("rr", None)
            else:
                reg["rr"] = saved
        from modules import replies
        inst = make_inst()
        inst.me_id = OTHER

        ev = FakeEvent("s!sreply hola", chat_id=10, out=False,
                       is_private=False, sender_id=OWNER)
        so = self.sa._SuperEvent(ev, "!sreply hola")
        self.assertTrue(helpers.is_owner_event(so, OWNER),
                        "rewritten super event must bypass owner check")


class DelaySuffixTests(unittest.IsolatedAsyncioTestCase):
    """Per-run `delay 0.2` suffix parsing + wiring into loop commands."""

    # ---------------------------------------------------------------- #
    # parse_delay_suffix helper
    # ---------------------------------------------------------------- #
    def test_parse_delay_suffix_basic(self):
        self.assertEqual(helpers.parse_delay_suffix("hello delay 0.2"),
                         ("hello", 0.2))
        self.assertEqual(helpers.parse_delay_suffix("hello delay=0.5"),
                         ("hello", 0.5))
        self.assertEqual(helpers.parse_delay_suffix("supremenc x delay 1"),
                         ("supremenc x", 1.0))
        self.assertEqual(helpers.parse_delay_suffix("delay 0.3"),
                         ("", 0.3))

    def test_parse_delay_suffix_no_suffix(self):
        self.assertEqual(helpers.parse_delay_suffix("hello world"),
                         ("hello world", None))
        self.assertEqual(helpers.parse_delay_suffix(""),
                         ("", None))
        self.assertEqual(helpers.parse_delay_suffix("spm hi delay"),
                         ("spm hi delay", None))
        self.assertEqual(helpers.parse_delay_suffix("delay notanumber"),
                         ("delay notanumber", None))

    def test_parse_delay_suffix_mid_text_untouched(self):
        # suffix must be trailing; embedded 'delay 0.2' stays in text
        self.assertEqual(helpers.parse_delay_suffix("use delay 0.2 now"),
                         ("use delay 0.2 now", None))

    def test_parse_delay_suffix_zero_neg_clamped(self):
        clean, d = helpers.parse_delay_suffix("x delay 0")
        self.assertEqual(d, 0.0)
        self.assertEqual(clean, "x")

    # ---------------------------------------------------------------- #
    # wiring into automation.py loop commands
    # ---------------------------------------------------------------- #
    async def test_spm_uses_delay_override(self):
        inst = make_inst()
        started = []
        inst.tasks.start = lambda coro, c, f: started.append(coro)
        ev = FakeEvent("!spm attack delay 0.25", chat_id=1)
        await automation.cmd_spm(inst, ev)
        self.assertEqual(len(started), 1)
        self.assertIn("delay 0.25s", ev.replies[0])
        self.assertEqual(started[0].cr_frame.f_locals["text"], "attack")
        self.assertEqual(started[0].cr_frame.f_locals["delay"], 0.25)
        started[0].close()

    async def test_spm_default_delay_when_no_suffix(self):
        inst = make_inst()
        started = []
        inst.tasks.start = lambda coro, c, f: started.append(coro)
        ev = FakeEvent("!spm attack", chat_id=1)
        await automation.cmd_spm(inst, ev)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0].cr_frame.f_locals["delay"],
                         inst.state.delays["spm"])
        started[0].close()

    async def test_mixloop_delay_override(self):
        inst = make_inst()
        inst.state.mixes["demo"] = ["a", "b"]
        started = []
        inst.tasks.start = lambda coro, c, f: started.append(coro)
        ev = FakeEvent("!mixloop demo delay 0.4", chat_id=1)
        await automation.cmd_mixloop(inst, ev)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0].cr_frame.f_locals["name"], "demo")
        self.assertEqual(started[0].cr_frame.f_locals["delay"], 0.4)
        started[0].close()

    async def test_emoloop_delay_override(self):
        inst = make_inst()
        inst.state.copy_buffers["reply"] = None
        started = []
        inst.tasks.start = lambda coro, c, f: started.append(coro)
        ev = FakeEvent("!emoloop buzz delay 0.3", chat_id=1)
        await automation.cmd_emoloop(inst, ev)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0].cr_frame.f_locals["text"], "buzz")
        self.assertEqual(started[0].cr_frame.f_locals["delay"], 0.3)
        started[0].close()

    async def test_cspam_delay_override(self):
        inst = make_inst()
        inst.state.copy_buffers["raid"] = None
        started = []
        inst.tasks.start = lambda coro, c, f: started.append(coro)
        ev = FakeEvent("!cspam art delay 0.2", chat_id=1)
        await automation.cmd_cspam(inst, ev)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0].cr_frame.f_locals["text"], "art")
        self.assertEqual(started[0].cr_frame.f_locals["delay"], 0.2)
        started[0].close()

    # ---------------------------------------------------------------- #
    # wiring into nc.py loops
    # ---------------------------------------------------------------- #
    async def test_snc_delay_override(self):
        inst = make_inst()
        started = []
        inst.tasks.start = lambda coro, c, f: started.append(coro)
        ev = FakeEvent("!snc otter delay 0.5", chat_id=1)
        await ncs.cmd_snc(inst, ev)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0].cr_frame.f_locals["base_text"], "otter")
        self.assertEqual(started[0].cr_frame.f_locals["delay"], 0.5)
        started[0].close()

    async def test_kengnc_delay_override(self):
        inst = make_inst()
        started = []
        inst.tasks.start = lambda coro, c, f: started.append(coro)
        ev = FakeEvent("!kengnc supremacy delay 0.1", chat_id=1)
        await ncs.cmd_kengnc(inst, ev)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0].cr_frame.f_locals["base_name"],
                         "supremacy")
        self.assertEqual(started[0].cr_frame.f_locals["delay"], 0.1)
        started[0].close()


class FontTests(unittest.IsolatedAsyncioTestCase):
    """10-font system: conversion, state persistence, commands, send patch."""

    EXPECTED = {
        1: "𝑇𝑒𝑎𝑚 𝑆𝑢𝑝𝑟𝑒𝑚𝑒",
        2: "𝙏𝙚𝙖𝙢 𝙎𝙪𝙥𝙧𝙚𝙢𝙚",
        3: "𝐓𝐞𝐚𝐦 𝐒𝐮𝐩𝐫𝐞𝐦𝐞",
        4: "Tҽαɱ Sυρɾҽɱҽ",
        5: "𝒯𝑒𝒶𝓂 𝒮𝓊𝓅𝓇𝑒𝓂𝑒",
        6: "𝓣𝓮𝓪𝓶 𝓢𝓾𝓹𝓻𝓮𝓶𝓮",
        7: "𝕿𝖊𝖆𝖒 𝕾𝖚𝖕𝖗𝖊𝖒𝖊",
        8: "ᴛᴇᴀᴍ ꜱᴜᴘʀᴇᴍᴇ",
        9: "Tᴇᴀᴍ Sᴜᴘʀᴇᴍᴇ",
        10: "𝚃𝚎𝚊𝚖 𝚂𝚞𝚙𝚛𝚎𝚖𝚎",
    }

    def import_fonts(self):
        from modules import fonts as F
        from modules import fonts_cmd as FC
        return F, FC

    # ------------------------------------------------------------ #
    # conversion core
    # ------------------------------------------------------------ #
    def test_all_ten_fonts_match_expected_samples(self):
        F, FC = self.import_fonts()
        for fid, name, sample in F.get_font_list():
            self.assertEqual(sample, self.EXPECTED[fid],
                             f"font {fid} ({name}) sample mismatch")

    def test_convert_invalid_ids_unchanged(self):
        F, FC = self.import_fonts()
        for bad in (0, 11, -1, None, "", "abc"):
            self.assertEqual(F.convert_text("Hello World", bad), "Hello World")

    def test_is_valid_font_boundaries(self):
        F, FC = self.import_fonts()
        self.assertFalse(F.is_valid_font(0))
        self.assertFalse(F.is_valid_font(11))
        self.assertTrue(F.is_valid_font(1))
        self.assertTrue(F.is_valid_font(10))

    def test_convert_preserves_unknown_chars(self):
        F, FC = self.import_fonts()
        out = F.convert_text("A B!@# 123", 2)
        self.assertEqual(out, "𝘼 𝘽!@# 123")

    def test_font3_bold_converts_normally(self):
        F, FC = self.import_fonts()
        self.assertEqual(F.convert_text("Supreme", 3), "𝐒𝐮𝐩𝐫𝐞𝐦𝐞")

    # ------------------------------------------------------------ #
    # state persistence
    # ------------------------------------------------------------ #
    def test_user_font_roundtrip(self):
        db = FakeSettingsDB()
        s1 = UserState(OWNER, db, Path("."))
        s1.set_font(OWNER, 5)
        self.assertEqual(s1.get_font(OWNER), 5)
        s2 = UserState(OWNER, db, Path("."))
        self.assertEqual(s2.get_font(OWNER), 5)
        s2.set_font(OWNER, 0)
        self.assertEqual(s2.get_font(OWNER), 0)
        s3 = UserState(OWNER, db, Path("."))
        self.assertEqual(s3.get_font(OWNER), 0)

    def test_font_state_scoped_per_user(self):
        db = FakeSettingsDB()
        s = UserState(OWNER, db, Path("."))
        s.set_font(OTHER, 3)
        self.assertEqual(s.get_font(OWNER), 0)
        self.assertEqual(s.get_font(OTHER), 3)

    # ------------------------------------------------------------ #
    # commands
    # ------------------------------------------------------------ #
    async def test_cmd_setfont_sets_state(self):
        F, FC = self.import_fonts()
        inst = make_inst()
        ev = FakeEvent("!font5", chat_id=1)
        await FC._cmd_setfont(inst, ev)
        self.assertEqual(inst.state.get_font(OWNER), 5)
        self.assertTrue(ev.replies[0].startswith("✅ ꜰᴏɴᴛ"))
        self.assertIn("𝒯𝑒𝒶𝓂 𝒮𝓊𝓅𝓇𝑒𝓂𝑒", ev.replies[0])

    async def test_cmd_setfont_invalid_range(self):
        F, FC = self.import_fonts()
        inst = make_inst()
        ev = FakeEvent("!font99", chat_id=1)
        await FC._cmd_setfont(inst, ev)
        self.assertEqual(inst.state.get_font(OWNER), 0)
        self.assertIn("1-10", ev.replies[0])

    async def test_cmd_ft_returns_converted_text_only(self):
        F, FC = self.import_fonts()
        inst = make_inst()
        ev = FakeEvent("!ft 9 Hello 42", chat_id=1)
        await FC._cmd_ft(inst, ev)
        self.assertEqual(ev.replies[0], "Hᴇʟʟᴏ 42")

    async def test_cmd_ft_usage_error(self):
        F, FC = self.import_fonts()
        inst = make_inst()
        ev = FakeEvent("!ft 9", chat_id=1)
        await FC._cmd_ft(inst, ev)
        self.assertIn("ᴜꜱᴀɢᴇ", ev.replies[0])

    async def test_cmd_fontrestore_resets(self):
        F, FC = self.import_fonts()
        inst = make_inst()
        inst.state.set_font(OWNER, 2)
        ev = FakeEvent("!fontrestore", chat_id=1)
        await FC._cmd_fontrestore(inst, ev)
        self.assertEqual(inst.state.get_font(OWNER), 0)

    async def test_cmd_fontsetup_lists_all_fonts(self):
        F, FC = self.import_fonts()
        inst = make_inst()
        ev = FakeEvent("!fontsetup", chat_id=1)
        await FC._cmd_fontsetup(inst, ev)
        lines = "\n".join(ev.replies)
        self.assertIn(self.EXPECTED[1], lines)
        self.assertIn(self.EXPECTED[10], lines)
        self.assertIn("!fontrestore", lines)

    # ------------------------------------------------------------ #
    # send patch
    # ------------------------------------------------------------ #
    async def test_patch_client_font_converts_outgoing(self):
        F, FC = self.import_fonts()
        inst = make_inst()
        inst.state.set_font(OWNER, 6)
        FC.patch_client_font(inst.client, inst)
        await inst.client.send_message(123, "Team Supreme")
        sent = [c for c in inst.client.calls if c[0] == "send_message"]
        self.assertEqual(sent[-1][2], "𝓣𝓮𝓪𝓶 𝓢𝓾𝓹𝓻𝓮𝓶𝓮")

    async def test_patch_client_font_no_font_unchanged(self):
        F, FC = self.import_fonts()
        inst = make_inst()
        FC.patch_client_font(inst.client, inst)
        await inst.client.send_message(123, "hello")
        sent = [c for c in inst.client.calls if c[0] == "send_message"]
        self.assertEqual(sent[-1][2], "hello")

    async def test_patch_single_application_no_double_convert(self):
        F, FC = self.import_fonts()
        inst = make_inst()
        inst.state.set_font(OWNER, 5)
        FC.patch_client_font(inst.client, inst)
        FC.patch_client_font(inst.client, inst)  # must be idempotent
        await inst.client.send_message(123, "Supreme")
        sent = [c for c in inst.client.calls if c[0] == "send_message"]
        self.assertEqual(sent[-1][2], "𝒮𝓊𝓅𝓇𝑒𝓂𝑒")


class HostedBangSelfExclusionTests(unittest.IsolatedAsyncioTestCase):
    """b! must NEVER run on the sender's OWN hosted bot — only other
    tenants' bots (mirrors userbot s! self-exclusion)."""

    async def asyncSetUp(self):
        from hosted_bots import app as hb_app
        self.hb_app = hb_app

    # ---------------------------------------------------------------- #
    # _dash b! guards
    # ---------------------------------------------------------------- #
    async def _run_dash(self, text, bot_id, bot_owner, sender, run=True):
        from types import SimpleNamespace as NS

        calls = []

        async def _cb(update, context):
            calls.append("cb")

        class _Msg:
            def __init__(self, t):
                self.text = t

        class _Bot:
            id = bot_id

        class _Ctx:
            bot = _Bot()
            bot_data = {"hosted_commands_open": True}
            args = []

            @property
            def effective_user(self):
                return NS(id=sender)

        _update = NS(effective_message=_Msg(text), effective_user=NS(id=sender))

        from hosted_bots import core as hb_core
        saved = hb_core.BOT_OWNERS.get(bot_id)
        hb_core.BOT_OWNERS[bot_id] = bot_owner
        try:
            wrapped = self.hb_app._dash(_cb)
            await wrapped(_update, _Ctx())
        finally:
            if saved is None:
                hb_core.BOT_OWNERS.pop(bot_id, None)
            else:
                hb_core.BOT_OWNERS[bot_id] = saved
        if run:
            self.assertEqual(calls, ["cb"], text)
        else:
            self.assertEqual(calls, [], text)

    async def test_bang_skips_bot_owned_by_sender(self):
        await self._run_dash("b!kick x", bot_id=1111, bot_owner=OWNER,
                             sender=OWNER, run=False)

    async def test_bang_runs_on_other_tenants_bot(self):
        await self._run_dash("b!kick x", bot_id=1111, bot_owner=OTHER,
                             sender=OWNER, run=True)

    async def test_bang_uppercase_skips_own_bot(self):
        await self._run_dash("B!kick x", bot_id=1111, bot_owner=OWNER,
                             sender=OWNER, run=False)

    async def test_normal_prefix_not_affected_by_ownership(self):
        # plain !cmd still works on the owner's own bots
        await self._run_dash("!kick x", bot_id=1111, bot_owner=OWNER,
                             sender=OWNER, run=True)


if __name__ == "__main__":
    unittest.main()