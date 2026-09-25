"""NC (name-change) worker pacing: one yield per API call, max speed by default.

NC is the throughput-critical loop — it renames a chat in a cycle and the
requirement is that it runs as fast as Telegram accepts, with no artificial
ceiling. Two bugs used to work against that:

1. **Triple sleep.** Each title change slept three times: once inside
   ``flood_safe`` (``_sleep_gate``), once per bot in the worker loop, and once
   more per frame after the loop. Consequences: an operator who configured a
   1s delay actually got ~3s per rename, and even at delay=0 the worker burned
   three event-loop round-trips per rename.

2. **Silent failure spin.** ``flood_safe`` swallowed every exception and
   returned False. A worker whose bot lost admin rights therefore spun at full
   API speed forever — no log line, no status change, just an account marching
   toward a flood ban.

These tests pin the corrected behaviour: exactly one pacing yield per API
call, zero by default, and a failure-only backoff that resets on success.

Run:  python -m unittest tests.test_nc_worker -v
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

from hosted_bots import core  # noqa: E402

OWNER = 4242
CHAT = -100999


class FakeBot:
    """Records set_chat_title calls; never touches the network."""

    def __init__(self, fail=False):
        self.id = 7001
        self.titles = []
        self.fail = fail

    async def set_chat_title(self, chat_id, title, **kwargs):
        if self.fail:
            raise RuntimeError("not enough admin rights")
        self.titles.append(title)
        return True


class _SleepRecorder:
    """Stands in for ``core.asyncio`` and records every sleep the module makes.

    Counting sleeps is the only way to assert pacing precisely: with delay=0
    the wall-clock difference between one yield and three is microseconds, but
    the *number* of yields is exactly what regressed.
    """

    def __init__(self, real):
        self._real = real
        self.calls = []

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def sleep(self, delay, *args, **kwargs):
        self.calls.append(delay)
        # Do not actually wait during tests; still yield so the loop can run.
        return await self._real.sleep(0)

    @property
    def nonzero(self):
        return [c for c in self.calls if c]


class NcWorkerTest(unittest.TestCase):

    def setUp(self):
        self.real_asyncio = core.asyncio
        self.rec = _SleepRecorder(self.real_asyncio)
        core.asyncio = self.rec
        core.TENANT_BOTS[OWNER] = [FakeBot()]
        core.TENANT_DELAYS[OWNER] = 0.0
        core._NC_WORKERS = {}

    def tearDown(self):
        core.asyncio = self.real_asyncio
        core.TENANT_BOTS.pop(OWNER, None)
        core.TENANT_DELAYS.pop(OWNER, None)

    async def _run_frames(self, frames, n_renames, delay=0.0):
        """Run the worker until it has applied n_renames titles, then cancel."""
        bot = core.TENANT_BOTS[OWNER][0]
        task = asyncio.create_task(
            core._nc_worker(OWNER, CHAT, list(frames), delay))
        try:
            for _ in range(4000):
                if len(bot.titles) >= n_renames:
                    return bot
                await asyncio.sleep(0)
            raise AssertionError(
                f"worker applied only {len(bot.titles)} of {n_renames} renames")
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    def test_configured_delay_is_applied_once_per_rename(self):
        """Regression: this used to be 3 sleeps per rename."""
        core.TENANT_DELAYS[OWNER] = 0.5
        asyncio.run(self._run_frames(["A", "B", "C"], n_renames=6))
        paced = self.rec.nonzero
        self.assertEqual(len(paced), 6,
                         f"expected exactly one 0.5s yield per rename, got "
                         f"{len(paced)}: {paced}")
        self.assertTrue(all(abs(p - 0.5) < 1e-9 for p in paced),
                        f"every yield must equal the configured delay: {paced}")

    def test_explicit_delay_argument_wins_over_tenant_delay(self):
        core.TENANT_DELAYS[OWNER] = 0.0
        asyncio.run(self._run_frames(["A", "B"], n_renames=4, delay=0.25))
        self.assertEqual(len(self.rec.nonzero), 4)
        self.assertTrue(all(abs(p - 0.25) < 1e-9 for p in self.rec.nonzero))

    def test_zero_delay_means_no_pacing_at_all(self):
        """The requirement: NC runs at max speed unless an operator opts in."""
        core.TENANT_DELAYS[OWNER] = 0.0
        asyncio.run(self._run_frames(["A", "B", "C", "D"], n_renames=8))
        self.assertEqual(self.rec.nonzero, [],
                         "a healthy worker with delay=0 must never sleep for "
                         "pacing — only cooperative zero-yields")
        self.assertTrue(all(c == 0 for c in self.rec.calls),
                        f"unexpected nonzero sleep: {self.rec.calls}")

    def test_frames_cycle_in_order(self):
        bot = asyncio.run(self._run_frames(["A", "B", "C"], n_renames=7))
        self.assertEqual(bot.titles, ["A", "B", "C", "A", "B", "C", "A"])

    def test_all_tenant_bots_get_the_title(self):
        bots = [FakeBot(), FakeBot(), FakeBot()]
        core.TENANT_BOTS[OWNER] = bots

        async def scenario():
            task = asyncio.create_task(
                core._nc_worker(OWNER, CHAT, ["A", "B"], 0.0))
            try:
                for _ in range(4000):
                    if all(b.titles for b in bots):
                        return
                    await asyncio.sleep(0)
                raise AssertionError("not every bot was renamed")
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        asyncio.run(scenario())
        for b in bots:
            self.assertEqual(b.titles[0], "A")

    def test_failure_does_not_spin_at_full_speed(self):
        """A permanently failing worker must back off, not hammer the API."""
        core.TENANT_BOTS[OWNER] = [FakeBot(fail=True)]

        async def scenario():
            task = asyncio.create_task(
                core._nc_worker(OWNER, CHAT, ["A"], 0.0))
            try:
                for _ in range(2000):
                    if len(self.rec.nonzero) >= 3:
                        return
                    await asyncio.sleep(0)
                raise AssertionError("no backoff sleeps recorded")
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        asyncio.run(scenario())
        backoffs = self.rec.nonzero
        self.assertGreaterEqual(len(backoffs), 3)
        self.assertEqual(backoffs, sorted(backoffs),
                         f"backoff must grow, got {backoffs}")
        self.assertLessEqual(max(backoffs), 60.0, "backoff must stay bounded")

    def test_success_after_failure_resets_backoff(self):
        """Backing off must not become a permanent slowdown once it recovers."""
        bot = FakeBot(fail=True)
        core.TENANT_BOTS[OWNER] = [bot]

        async def scenario():
            task = asyncio.create_task(
                core._nc_worker(OWNER, CHAT, ["A"], 0.0))
            try:
                for _ in range(3000):
                    if len(self.rec.nonzero) >= 3:
                        break
                    await asyncio.sleep(0)
                bot.fail = False           # operator fixes admin rights
                self.recovered_at = len(self.rec.calls)
                for _ in range(3000):
                    if bot.titles:
                        return
                    await asyncio.sleep(0)
                raise AssertionError("worker never recovered")
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        asyncio.run(scenario())
        # Only sleeps from the recovery point onward count: the backoff values
        # recorded while the bot was broken are correct behaviour, not leakage.
        after = self.rec.calls[self.recovered_at:]
        self.assertTrue(after, "worker recorded no activity after recovery")
        self.assertTrue(all(c == 0 for c in after),
                        f"pacing did not reset after recovery: {after}")

    def test_no_hosted_bots_does_not_hot_spin(self):
        """Idle waiting is not pacing: with nothing hosted the worker must not
        burn a core in a tight loop."""
        core.TENANT_BOTS[OWNER] = []

        async def scenario():
            task = asyncio.create_task(
                core._nc_worker(OWNER, CHAT, ["A"], 0.0))
            try:
                for _ in range(500):
                    if self.rec.nonzero:
                        return
                    await asyncio.sleep(0)
                raise AssertionError("idle worker never slept")
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        asyncio.run(scenario())
        self.assertTrue(all(c >= 1.0 for c in self.rec.nonzero),
                        f"idle wait must be >=1s, got {self.rec.nonzero}")

    def test_empty_frames_does_not_hot_spin(self):
        async def scenario():
            task = asyncio.create_task(core._nc_worker(OWNER, CHAT, [], 0.0))
            try:
                for _ in range(500):
                    if self.rec.nonzero:
                        return
                    await asyncio.sleep(0)
                raise AssertionError("worker with no frames never slept")
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        asyncio.run(scenario())
        self.assertTrue(all(c >= 1.0 for c in self.rec.nonzero))

    def test_stop_removes_worker_registry_entry(self):
        """The real stop path is core.cancel_tasks(owner, "nc", chat). It must
        drop both the TENANT_TASKS entry and the _NC_WORKERS slot, otherwise a
        status command keeps reporting a worker that no longer exists."""
        async def scenario():
            core.start_nc(OWNER, CHAT, ["A", "B"])
            self.assertIn(CHAT, core._get_nc_workers_for(OWNER))
            await asyncio.sleep(0)          # let the worker actually start
            core.cancel_tasks(OWNER, "nc", CHAT)
            for _ in range(200):
                if CHAT not in core._get_nc_workers_for(OWNER):
                    return
                await asyncio.sleep(0)
            raise AssertionError("stop left a stale NC registry entry")

        asyncio.run(scenario())


class FloodSafeTest(unittest.TestCase):

    def setUp(self):
        self.real_asyncio = core.asyncio
        self.rec = _SleepRecorder(self.real_asyncio)
        core.asyncio = self.rec
        core.TENANT_DELAYS[OWNER] = 0.0

    def tearDown(self):
        core.asyncio = self.real_asyncio
        core.TENANT_DELAYS.pop(OWNER, None)

    def test_pace_argument_overrides_the_gate(self):
        async def ok():
            return True

        asyncio.run(core.flood_safe(ok, pace=0.75))
        self.assertIn(0.75, self.rec.calls)

    def test_error_is_reported_not_swallowed(self):
        """A caller passing a logger must actually hear about failures."""
        class Collector:
            def __init__(self):
                self.lines = []

            def info(self, msg, *args):
                self.lines.append(msg % args if args else msg)

        log = Collector()

        async def boom():
            raise RuntimeError("chat not found")

        result = asyncio.run(core.flood_safe(boom, pace=0, log=log))
        self.assertFalse(result)
        self.assertTrue(any("chat not found" in ln for ln in log.lines),
                        f"failure was swallowed; log lines: {log.lines}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
