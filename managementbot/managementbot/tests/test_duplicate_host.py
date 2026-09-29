"""A bot token already hosted anywhere in the fleet must not be hosted twice.

Telegram allows exactly ONE getUpdates poller per bot token. A second host does
not fail in isolation — the API returns 409 Conflict to *both* connections, so
the duplicate silently kills the bot that was already working. The check that
existed only looked at the local process's token list, which under sharding
covers one shard out of N: a token hosted on shard 0 was invisible to shard 1,
so the same bot could be hosted twice and both copies would go dark.

These tests pin the fleet-wide refusal in both modes, and that it refuses
rather than taking over (auto-unhosting would let anyone with a token kick its
real owner offline).

Run:  python -m unittest tests.test_duplicate_host -v
"""
import asyncio
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("BOT_TOKEN", "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
os.environ.setdefault("OWNER_ID", "111")

from bot_hosting import BotHostManager, duplicate_host_message  # noqa: E402
from shard.topology import ShardPlan                            # noqa: E402

OWNER = 4242
OTHER = 9999
# Must satisfy bot_hosting.TOKEN_RE exactly: ^\d{5,12}:[A-Za-z0-9_-]{35}$
TOKEN = "5001123456:" + "A" * 35


class DuplicateMessageTest(unittest.TestCase):
    """The wording, since it is the only thing the user actually sees."""

    def test_own_bot_says_your_account(self):
        msg = duplicate_host_message(OWNER, OWNER, "mybot")
        self.assertIn("@mybot", msg)
        self.assertIn("already hosted on your account", msg)
        self.assertIn("409", msg, "must explain WHY it is refused")

    def test_other_tenants_bot_says_another_account(self):
        msg = duplicate_host_message(OTHER, OWNER, "theirbot")
        self.assertIn("another account", msg)
        self.assertIn("409", msg)

    def test_other_owners_identity_is_not_leaked(self):
        """Disclosing who holds a token would let a user enumerate and
        target other tenants."""
        msg = duplicate_host_message(OTHER, OWNER, "theirbot")
        self.assertNotIn(str(OTHER), msg)

    def test_offers_a_recovery_path(self):
        msg = duplicate_host_message(OTHER, OWNER, "theirbot")
        self.assertIn("BotFather", msg, "must tell them how to get out")

    def test_own_bot_points_at_the_right_commands(self):
        msg = duplicate_host_message(OWNER, OWNER, "mybot")
        self.assertIn("/mybots", msg)
        self.assertIn("/unhost", msg)

    def test_missing_username_does_not_render_empty_handle(self):
        msg = duplicate_host_message(OWNER, OWNER, "")
        self.assertNotIn("@@", msg)
        self.assertNotIn(" @ ", msg)

    def test_non_numeric_owner_is_treated_as_foreign(self):
        """A malformed cache entry must fail closed (refuse), not open."""
        msg = duplicate_host_message(None, OWNER, "x")
        self.assertIn("another account", msg)


class _FakeApp:
    def __init__(self, bot):
        self.bot = bot


class _FakeBot:
    def __init__(self, username, token=TOKEN):
        self.username = username
        self.id = 5001
        # _app_for_token matches on app.bot.token; without it the lookup
        # raises AttributeError and the manager falls back to no username.
        self.token = token


class SingleProcessDuplicateTest(unittest.TestCase):
    """BotHostManager: the token is in this process."""

    def setUp(self):
        self.host = BotHostManager(db=None)
        self.host.tokens = [TOKEN]
        self.host.owners = {TOKEN: OTHER}
        self.host.apps = [_FakeApp(_FakeBot("theirbot"))]

    def test_refuses_a_token_another_tenant_holds(self):
        ok, msg, bot = asyncio.run(self.host.clone_bot(TOKEN, OWNER))
        self.assertFalse(ok)
        self.assertIsNone(bot)
        self.assertIn("another account", msg)
        self.assertIn("409", msg)

    def test_refuses_the_callers_own_already_hosted_token(self):
        self.host.owners = {TOKEN: OWNER}
        ok, msg, bot = asyncio.run(self.host.clone_bot(TOKEN, OWNER))
        self.assertFalse(ok)
        self.assertIn("already hosted on your account", msg)

    def test_includes_the_bot_username_when_known(self):
        ok, msg, _ = asyncio.run(self.host.clone_bot(TOKEN, OWNER))
        self.assertIn("@theirbot", msg)

    def test_existing_host_is_left_running(self):
        """Refusing must not disturb the bot that already works."""
        asyncio.run(self.host.clone_bot(TOKEN, OWNER))
        self.assertEqual(self.host.tokens, [TOKEN])
        self.assertEqual(len(self.host.apps), 1)

    def test_exposes_is_token_hosted(self):
        self.assertTrue(hasattr(self.host, "is_token_hosted"))
        self.assertTrue(self.host.is_token_hosted(TOKEN))
        self.assertFalse(self.host.is_token_hosted("1:zzz"))


class ShardedDuplicateTest(unittest.TestCase):
    """RemoteBotHost: the token may live on a DIFFERENT shard than the target.

    This is the case the old per-process check could not see. The plan routes
    by owner_id, so OWNER and OTHER land on different shards whenever the
    fleet has more than one.
    """

    def _make_host(self, shard_count=4):
        from remote_host import RemoteBotHost
        plan = ShardPlan(shard_count=shard_count)
        host = RemoteBotHost(plan=plan, clients={})
        # Simulate a snapshot already received from every shard.
        host._owners = {TOKEN: OTHER}
        host._by_ref = {TOKEN.lower(): {"token": TOKEN, "owner_id": OTHER,
                                        "username": "theirbot",
                                        "bot_id": 5001, "running": True,
                                        "shard_index": plan.shard_for(OTHER)}}
        host._tokens = [TOKEN]
        host._bots_by_owner = {OTHER: [{"id": 5001, "username": "theirbot",
                                        "token": TOKEN, "running": True}]}
        host._tenant_ids = {OTHER}
        host._running = True
        return host, plan

    def test_target_shard_differs_from_holding_shard(self):
        """Guard the premise: the two tenants must be on different shards, or
        this test would pass even with the old local-only check."""
        _, plan = self._make_host(shard_count=4)
        self.assertNotEqual(plan.shard_for(OWNER), plan.shard_for(OTHER),
                            "pick a shard count where the owners differ")

    def test_refuses_cross_shard_duplicate(self):
        host, plan = self._make_host(shard_count=4)
        self.assertNotEqual(plan.shard_for(OWNER), plan.shard_for(OTHER))

        async def scenario():
            # No client is registered for the destination shard, so if the
            # duplicate check were skipped this would raise ShardUnavailable
            # or attempt an IPC call instead of refusing cleanly.
            return await host.clone_bot(TOKEN, OWNER)

        ok, msg, bot = asyncio.run(scenario())
        self.assertFalse(ok)
        self.assertIsNone(bot)
        self.assertIn("another account", msg)
        self.assertIn("@theirbot", msg)

    def test_refuses_own_bot_on_a_different_shard(self):
        """A user re-hosting their own bot must also be refused, and told it is
        already live, even when it sits on another shard."""
        from remote_host import RemoteBotHost
        plan = ShardPlan(shard_count=4)
        host = RemoteBotHost(plan=plan, clients={})
        host._owners = {TOKEN: OWNER}
        host._by_ref = {TOKEN.lower(): {"token": TOKEN, "owner_id": OWNER,
                                        "username": "mybot", "bot_id": 5001,
                                        "running": True, "shard_index": 0}}
        ok, msg, _ = asyncio.run(host.clone_bot(TOKEN, OWNER))
        self.assertFalse(ok)
        self.assertIn("already hosted on your account", msg)

    def test_is_token_hosted_is_fleet_wide(self):
        host, _ = self._make_host(shard_count=4)
        self.assertTrue(host.is_token_hosted(TOKEN))
        self.assertFalse(host.is_token_hosted("1:unknown"))

    def test_finds_owner_via_ref_index_when_map_lacks_it(self):
        host, _ = self._make_host(shard_count=4)
        host._owners = {}                     # snapshot arrived partially
        self.assertEqual(host._find_token_owner(TOKEN), OTHER)

    def test_stale_refresh_failure_does_not_open_the_gate(self):
        """If the pre-check refresh throws, the cached answer must still be
        used rather than defaulting to "not hosted"."""
        host, _ = self._make_host(shard_count=4)

        async def boom():
            raise RuntimeError("all shards down")

        host._refresh = boom
        ok, msg, _ = asyncio.run(host.clone_bot(TOKEN, OWNER))
        self.assertFalse(ok)
        self.assertIn("another account", msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
