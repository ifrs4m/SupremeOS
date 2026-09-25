"""Hosted-bot command flags (-d / -q / -r / -t / -u / -b) must actually work.

These were silently broken: ``_dash`` tried ``update.message = proxy`` and
``msg.text = clean``, but PTB v20+ declares ``__slots__`` on ``Message`` and
``Update`` and raises ``AttributeError`` on any write. Both were wrapped in
``try: ... except Exception: pass``, so every output flag became a no-op and
nothing ever logged it.

The replacement installs a proxy *bot* via ``Message.set_bot()`` (the
supported mutation point) — ``reply_text`` and friends all dispatch through
``self._bot``, so intercepting the bot intercepts every reply a command
makes, without changing any command's code.

Run:  python -m unittest tests.test_hosted_flags -v
"""
import asyncio
import datetime
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("BOT_TOKEN", "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
os.environ.setdefault("OWNER_ID", "111")

from telegram import Bot, Chat, Message, Update, User          # noqa: E402
from telegram.ext import CallbackContext                       # noqa: E402

from hosted_bots import app as hosted_app                       # noqa: E402
from hosted_bots import core                                    # noqa: E402

OWNER = 111
CHAT = -1001234567890


class RecordingBot:
    """Stand-in for a PTB Bot: records sends, never touches the network."""

    def __init__(self):
        self.sent = []
        self.deleted = []
        self.id = 5001
        self.token = "5001:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
        self.username = "test_bot"
        self._next_id = 100

    async def send_message(self, chat_id=None, text=None, **kwargs):
        self._next_id += 1
        self.sent.append({"chat_id": chat_id, "text": text, "kwargs": kwargs,
                          "message_id": self._next_id})
        return _SentMessage(self._next_id, chat_id, text, self)

    async def send_photo(self, chat_id=None, photo=None, **kwargs):
        self._next_id += 1
        self.sent.append({"chat_id": chat_id, "photo": True, "kwargs": kwargs,
                          "message_id": self._next_id})
        return _SentMessage(self._next_id, chat_id, None, self)

    async def delete_message(self, chat_id=None, message_id=None, **kwargs):
        self.deleted.append((chat_id, message_id))
        return True

    async def set_chat_title(self, *a, **k):
        return True


class _SentMessage:
    def __init__(self, message_id, chat_id, text, bot):
        self.message_id = message_id
        self.chat_id = chat_id
        self.text = text
        self._bot = bot

    async def delete(self):
        return await self._bot.delete_message(self.chat_id, self.message_id)

    async def edit_text(self, text, **kwargs):
        self.text = text
        return self


class FlagTestBase(unittest.TestCase):

    def setUp(self):
        self.bot = RecordingBot()
        # Every command under test replies once, so the flag's effect on
        # output is directly observable.
        self.replies = []

        async def cb(update, context):
            self.replies.append(update)
            await update.effective_message.reply_text("command output")

        self.cb = cb
        self.wrapped = hosted_app._dash(cb)
        core.BOT_OWNERS[self.bot.id] = OWNER
        core.TENANT_BOTS[OWNER] = []

    def tearDown(self):
        core.BOT_OWNERS.pop(self.bot.id, None)
        core.TENANT_TASKS.pop(OWNER, None)

    def _make(self, text, args=None):
        chat = Chat(id=CHAT, type="supergroup", title="grp")
        user = User(id=OWNER, first_name="owner", is_bot=False)
        msg = Message(message_id=1, date=datetime.datetime.now(), chat=chat,
                      from_user=user, text=text)
        msg.set_bot(self.bot)
        update = Update(update_id=1, message=msg)
        app = _FakeApplication(self.bot)
        ctx = CallbackContext(application=app, chat_id=CHAT, user_id=OWNER)
        ctx.args = list(args) if args is not None else text.split()[1:]
        return update, ctx


class _FakeApplication:
    """CallbackContext only needs .bot, .bot_data, .chat_data, .user_data."""

    def __init__(self, bot):
        self.bot = bot
        # CallbackContext.bot_data is a read-through property backed by the
        # Application, and PTB raises if you assign to it — so the flag lives
        # here, where the context will actually find it.
        self.bot_data = {"hosted_commands_open": True}
        self.chat_data = {}
        self.user_data = {}
        self.update_queue = None
        self.job_queue = None
        self.persistence = None


def _run(coro):
    return asyncio.run(coro)


class TestFlagsUnchanged(FlagTestBase):
    def test_no_flags_passes_through(self):
        update, ctx = self._make("!ping")
        _run(self.wrapped(update, ctx))
        self.assertEqual(len(self.replies), 1)
        self.assertEqual(len(self.bot.sent), 1, "reply must reach the group")
        self.assertEqual(self.bot.sent[0]["chat_id"], CHAT)
        self.assertIs(update.effective_message.get_bot(), self.bot,
                      "no proxy should be installed when no flags are present")


class TestRawFlag(FlagTestBase):
    def test_r_suppresses_all_output(self):
        update, ctx = self._make("!ping -r")
        _run(self.wrapped(update, ctx))
        self.assertEqual(len(self.replies), 1, "command must still run")
        self.assertEqual(self.bot.sent, [],
                         "-r must suppress every reply")

    def test_r_still_deletes_the_trigger_message(self):
        update, ctx = self._make("!ping -r")
        _run(self.wrapped(update, ctx))
        self.assertIn((CHAT, 1), self.bot.deleted)

    def test_chained_edits_on_suppressed_reply_do_not_crash(self):
        """Commands often do `m = await reply(...)` then `await m.edit_text(...)`.
        With output suppressed that must be a no-op, not an AttributeError."""
        seen = {}

        async def cb(update, context):
            m = await update.effective_message.reply_text("first")
            await m.edit_text("second")
            await m.delete()
            seen["ok"] = True

        wrapped = hosted_app._dash(cb)
        update, ctx = self._make("!ping -r")
        _run(wrapped(update, ctx))
        self.assertTrue(seen.get("ok"))
        self.assertEqual(self.bot.sent, [])


class TestQuietFlag(FlagTestBase):
    def test_q_redirects_output_to_owner_dm(self):
        update, ctx = self._make("!ping -q")
        _run(self.wrapped(update, ctx))
        self.assertEqual(len(self.bot.sent), 1)
        self.assertEqual(self.bot.sent[0]["chat_id"], OWNER,
                         "-q must DM the tenant owner, not post in the group")

    def test_q_drops_group_only_kwargs(self):
        """reply_to_message_id from the group is meaningless in a DM and makes
        Telegram reject the send."""
        async def cb(update, context):
            await update.effective_message.reply_text(
                "out", reply_to_message_id=999)

        wrapped = hosted_app._dash(cb)
        update, ctx = self._make("!ping -q")
        _run(wrapped(update, ctx))
        self.assertEqual(len(self.bot.sent), 1)
        self.assertNotIn("reply_to_message_id", self.bot.sent[0]["kwargs"])


class TestTimedFlag(FlagTestBase):
    def test_t_delivers_then_deletes_after_delay(self):
        update, ctx = self._make("!ping -t 1s")
        _run(self.wrapped(update, ctx))
        self.assertEqual(len(self.bot.sent), 1,
                         "-t must deliver the reply normally")
        self.assertEqual(self.bot.deleted, [],
                         "deletion must not happen immediately")

    def test_t_deletion_actually_fires(self):
        """The old implementation scheduled deletion from an empty list, so
        nothing was ever deleted. Verify the task really runs."""
        async def scenario():
            update, ctx = self._make("!ping -t 1s")
            await self.wrapped(update, ctx)
            self.assertEqual(len(self.bot.sent), 1)
            await asyncio.sleep(1.6)
            return list(self.bot.deleted)

        deleted = _run(scenario())
        sent_id = self.bot.sent[0]["message_id"]
        self.assertIn((CHAT, sent_id), deleted,
                      f"expected message {sent_id} to be deleted, got {deleted}")

    def test_t_pending_task_is_strongly_referenced(self):
        """asyncio only weak-refs tasks; without a strong holder the delete
        task can be garbage collected before it fires. Must be asserted while
        the loop is alive — closing the loop cancels and unregisters it."""
        async def scenario():
            update, ctx = self._make("!ping -t 30s")
            await self.wrapped(update, ctx)
            return len(hosted_app._PENDING_DELETES)

        self.assertEqual(_run(scenario()), 1,
                         "timed deletion must hold a strong task reference")


class TestDeleteFlag(FlagTestBase):
    def test_d_deletes_trigger_but_keeps_output(self):
        update, ctx = self._make("!ping -d")
        _run(self.wrapped(update, ctx))
        self.assertIn((CHAT, 1), self.bot.deleted)
        self.assertEqual(len(self.bot.sent), 1, "-d alone must not silence output")


class TestRoutingFlags(FlagTestBase):
    def test_u_is_skipped_by_hosted_bots(self):
        update, ctx = self._make("!nc1 -u hello")
        _run(self.wrapped(update, ctx))
        self.assertEqual(self.replies, [], "-u is userbot-only; hosted must skip")
        self.assertEqual(self.bot.sent, [])

    def test_b_runs_on_hosted_bots(self):
        update, ctx = self._make("!nc1 -b hello")
        _run(self.wrapped(update, ctx))
        self.assertEqual(len(self.replies), 1, "-b is hosted-only; must run")


class TestArgStripping(FlagTestBase):
    def test_flags_are_stripped_from_context_args(self):
        captured = {}

        async def cb(update, context):
            captured["args"] = list(context.args)
            captured["clean"] = hosted_app.clean_text(update)

        wrapped = hosted_app._dash(cb)
        update, ctx = self._make("!nc1 -q -t 5s hello world")
        _run(wrapped(update, ctx))
        self.assertEqual(captured["args"], ["hello", "world"],
                         "command must not see flag tokens as content")
        self.assertEqual(captured["clean"], "!nc1 hello world")

    def test_message_text_is_immutable_so_clean_text_is_the_accessor(self):
        """Guards the assumption the fix rests on: PTB forbids writing .text."""
        update, ctx = self._make("!ping -r")
        with self.assertRaises(AttributeError):
            update.effective_message.text = "x"

    def test_real_bot_is_restored_after_handling(self):
        """A leaked proxy would silently swallow later output that reuses the
        same Message object (background tasks, retries)."""
        update, ctx = self._make("!ping -r")
        _run(self.wrapped(update, ctx))
        self.assertIs(update.effective_message.get_bot(), self.bot)


class TestDurationParsing(unittest.TestCase):
    def test_units(self):
        self.assertEqual(hosted_app._dur_s("30"), 30)
        self.assertEqual(hosted_app._dur_s("5s"), 5)
        self.assertEqual(hosted_app._dur_s("2m"), 120)
        self.assertEqual(hosted_app._dur_s("2min"), 120)
        self.assertEqual(hosted_app._dur_s("1h"), 3600)
        self.assertEqual(hosted_app._dur_s("1d"), 86400)
        self.assertEqual(hosted_app._dur_s("garbage"), 30)


if __name__ == "__main__":
    unittest.main(verbosity=2)
