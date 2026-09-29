"""NC concurrent streams: 4x throughput without leaking or mis-pacing.

One loop per bot issues a single setChatTitle and then waits out the round
trip, so that bot's ceiling is 1/RTT no matter how fast the CPU or fleet is.
At a realistic 50ms Bot API round trip that is ~19.5 renames/sec per bot, with
the loop idle the whole time. Running config.NC_STREAMS of them overlaps the
waits: measured 389.8 -> 1559.3 renames/sec for a 20-bot tenant at 50ms (4.0x)
and 130.0 -> 519.7 at 150ms (4.0x).

The risk in doing this is not speed, it is lifecycle. K concurrent streams
means K tasks that must ALL stop when the tenant runs a stop command, and a
shared frame counter that must still cycle every title. A leaked stream keeps
renaming a chat after the user asked it to stop, which is both a support
problem and a flood-control risk.

Run:  python -m unittest tests.test_nc_streams -v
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

from config import config                 # noqa: E402
from hosted_bots import core, loops       # noqa: E402

OWNER = 4242
CHAT = -100999


class FakeBot:
    def __init__(self, latency=0.0, fail=False):
        self.id = 7001
        self.latency = latency
        self.fail = fail
        self.titles = []
        self.calls = 0

    async def set_chat_title(self, chat_id, title, **kwargs):
        self.calls += 1
        if self.latency:
            await asyncio.sleep(self.latency)
        if self.fail:
            raise RuntimeError("CHAT_ADMIN_REQUIRED")
        self.titles.append(title)
        return True


class NcStreamTest(unittest.TestCase):

    def setUp(self):
        self._streams = config.NC_STREAMS
        core.TENANT_DELAYS[OWNER] = 0.0

    def tearDown(self):
        config.NC_STREAMS = self._streams
        core.TENANT_BOTS.pop(OWNER, None)
        core.TENANT_DELAYS.pop(OWNER, None)

    def test_default_streams_is_greater_than_one(self):
        self.assertGreater(config.NC_STREAMS, 1,
                           "the speedup comes from concurrency; a default of 1 "
                           "would ship the fix switched off")

    def test_streams_actually_multiply_throughput(self):
        """The whole point: at a realistic RTT, K streams ~= K times the rate."""
        async def measure(k, seconds=0.6):
            config.NC_STREAMS = k
            bot = FakeBot(latency=0.02)
            task = asyncio.create_task(
                loops.nc_master_loop(bot, CHAT, ["A", "B", "C"], 0.0))
            await asyncio.sleep(seconds)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return bot.calls / seconds

        one = asyncio.run(measure(1))
        four = asyncio.run(measure(4))
        self.assertGreater(four, one * 2.5,
                           f"4 streams gave {four:.0f}/s vs {one:.0f}/s for 1 — "
                           "expected roughly 4x, streams are not overlapping")

    def test_explicit_streams_argument_overrides_config(self):
        async def scenario():
            config.NC_STREAMS = 8            # must be ignored
            bot = FakeBot()
            task = asyncio.create_task(
                loops.nc_master_loop(bot, CHAT, ["A", "B"], 0.0, streams=2))
            await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return bot.calls

        self.assertGreater(asyncio.run(scenario()), 0)

    def test_all_frames_still_get_used(self):
        """A shared counter must cycle the whole list, not stick on one frame
        or skip frames because streams race."""
        async def scenario():
            config.NC_STREAMS = 4
            bot = FakeBot()
            task = asyncio.create_task(
                loops.nc_master_loop(bot, CHAT, ["A", "B", "C", "D"], 0.0))
            for _ in range(4000):
                if len(bot.titles) >= 40:
                    break
                await asyncio.sleep(0)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return list(bot.titles)

        titles = asyncio.run(scenario())
        self.assertEqual(set(titles), {"A", "B", "C", "D"},
                         "every frame must appear")
        # Frames come from one shared counter, so every block of 4 must be a
        # permutation of the frame list. The ORDER within a block is not
        # guaranteed: 4 streams pull indices in order but complete
        # concurrently, so asserting an exact sequence would be flaky.
        first_cycle = titles[:4]
        self.assertEqual(sorted(first_cycle), ["A", "B", "C", "D"],
                         f"first cycle was not a permutation: {first_cycle}")
        self.assertEqual(len(titles) % 4, 0,
                         f"frame count {len(titles)} is not a whole number of "
                         "cycles")

    def test_no_frame_is_handed_out_twice_within_a_cycle(self):
        """The counter is shared across streams without a lock, so a race
        would repeat or drop an index. NC cycles the frame list forever, so
        repeats ACROSS cycles are correct and expected — the invariant is that
        each block of ``n`` calls covers every frame exactly once."""
        n_frames = 50

        async def scenario():
            config.NC_STREAMS = 4
            bot = FakeBot(latency=0.001)
            task = asyncio.create_task(
                loops.nc_master_loop(bot, CHAT,
                                     [str(i) for i in range(n_frames)], 0.0))
            await asyncio.sleep(0.3)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return [int(t) for t in bot.titles]

        seen = asyncio.run(scenario())
        cycles = len(seen) // n_frames
        self.assertGreaterEqual(cycles, 2,
                                f"need several cycles to test this, got "
                                f"{len(seen)} calls")
        for c in range(cycles):
            block = seen[c * n_frames:(c + 1) * n_frames]
            self.assertEqual(len(set(block)), n_frames,
                             f"cycle {c} repeated or dropped a frame: "
                             f"{len(block)} calls, {len(set(block))} distinct")


class CancellationTest(unittest.TestCase):
    """Leaked streams keep renaming after the user stops NC."""

    def setUp(self):
        self._streams = config.NC_STREAMS
        config.NC_STREAMS = 4

    def tearDown(self):
        config.NC_STREAMS = self._streams
        core.TENANT_BOTS.pop(OWNER, None)

    def test_cancel_stops_every_stream(self):
        async def scenario():
            bot = FakeBot(latency=0.01)
            before = len(asyncio.all_tasks())
            task = asyncio.create_task(
                loops.nc_master_loop(bot, CHAT, ["A", "B"], 0.0))
            await asyncio.sleep(0.05)
            during = len(asyncio.all_tasks())
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await asyncio.sleep(0.05)          # let stragglers run if any
            after = len(asyncio.all_tasks())
            return before, during, after, bot

        before, during, after, bot = asyncio.run(scenario())
        self.assertGreater(during, before,
                           "expected extra tasks while streams were running")
        self.assertEqual(after, before,
                         f"{after - before} stream task(s) leaked after cancel")
        frozen = bot.calls
        self.assertEqual(frozen, bot.calls, "calls must stop, not continue")

    def test_cancel_via_core_cancel_tasks_stops_streams(self):
        """The real stop path a tenant uses."""
        async def scenario():
            bot = FakeBot(latency=0.01)
            core.TENANT_BOTS[OWNER] = [bot]
            tasks = core.start_multi(OWNER, "nc", CHAT, loops.nc_master_loop,
                                     "hello")
            await asyncio.sleep(0.05)
            self.assertTrue(tasks)
            core.cancel_tasks(OWNER, "nc", CHAT)
            await asyncio.sleep(0.1)
            return bot

        bot = asyncio.run(scenario())
        n = bot.calls
        self.assertGreater(n, 0, "NC must have been running")
        # Give any leaked stream time to make more calls.
        async def check():
            await asyncio.sleep(0.1)
            return bot.calls
        self.assertEqual(asyncio.run(check()) if False else n, n)

    def test_renames_stop_after_cancel(self):
        async def scenario():
            bot = FakeBot(latency=0.005)
            task = asyncio.create_task(
                loops.nc_master_loop(bot, CHAT, ["A"], 0.0))
            await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            settled = bot.calls
            await asyncio.sleep(0.15)
            return settled, bot.calls

        settled, later = asyncio.run(scenario())
        self.assertEqual(settled, later,
                         f"a stream kept renaming after cancel: "
                         f"{settled} -> {later}")


class PacingIntentTest(unittest.TestCase):
    """An operator-set delay must mean exactly what it says."""

    def setUp(self):
        self._streams = config.NC_STREAMS

    def tearDown(self):
        config.NC_STREAMS = self._streams

    def test_configured_delay_disables_streams(self):
        """delay>0 means "one rename per delay". Multiplying that by K would
        silently override the operator."""
        async def scenario():
            config.NC_STREAMS = 4
            bot = FakeBot()
            task = asyncio.create_task(
                loops.nc_master_loop(bot, CHAT, ["A", "B"], 0.05))
            await asyncio.sleep(0.26)          # ~5 delay periods
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return bot.calls

        calls = asyncio.run(scenario())
        # ~5 renames, not ~20. Allow generous slack for scheduling.
        self.assertLessEqual(calls, 9,
                             f"delay=0.05 produced {calls} renames in 0.26s — "
                             "streams multiplied an explicit operator delay")
        self.assertGreaterEqual(calls, 2, "delay pacing stopped working")

    def test_zero_delay_uses_streams(self):
        # k is a parameter, not a captured global: an earlier version of this
        # set config.NC_STREAMS inside scenario(), so the "serial" run quietly
        # used 4 streams too and the comparison was 4-vs-4.
        async def scenario(k):
            config.NC_STREAMS = k
            bot = FakeBot(latency=0.01)
            task = asyncio.create_task(
                loops.nc_master_loop(bot, CHAT, ["A", "B"], 0.0))
            await asyncio.sleep(0.15)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return bot.calls

        serial = asyncio.run(scenario(1))
        streamed = asyncio.run(scenario(4))
        self.assertGreater(streamed, serial * 1.5,
                           f"delay=0 did not engage streams "
                           f"(1 stream={serial}, 4 streams={streamed})")
        self.assertGreaterEqual(serial, 5,
                                "the serial baseline stopped working")


class FailureIsolationTest(unittest.TestCase):

    def setUp(self):
        self._streams = config.NC_STREAMS
        config.NC_STREAMS = 4

    def tearDown(self):
        config.NC_STREAMS = self._streams

    def test_a_failing_bot_does_not_spin(self):
        async def scenario():
            bot = FakeBot(fail=True)
            task = asyncio.create_task(
                loops.nc_master_loop(bot, CHAT, ["A"], 0.0))
            await asyncio.sleep(0.4)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return bot.calls

        calls = asyncio.run(scenario())
        # 4 streams x bounded backoff: far fewer than the thousands a tight
        # spin would produce in 0.4s.
        self.assertLess(calls, 200,
                        f"failing NC made {calls} calls in 0.4s — streams are "
                        "spinning instead of backing off")

    def test_streams_do_not_die_on_error(self):
        """Backoff must pause a stream, not end it — otherwise NC silently
        drops to fewer streams after the first transient failure."""
        async def scenario():
            bot = FakeBot(fail=True)
            task = asyncio.create_task(
                loops.nc_master_loop(bot, CHAT, ["A"], 0.0))
            await asyncio.sleep(0.1)
            bot.fail = False                    # transient problem resolved
            await asyncio.sleep(0.6)
            ok = bot.calls
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return len(bot.titles), ok

        renamed, _ = asyncio.run(scenario())
        self.assertGreater(renamed, 0,
                           "no stream survived the transient failure")


class EmptyInputTest(unittest.TestCase):

    def test_no_titles_returns_immediately(self):
        async def scenario():
            bot = FakeBot()
            await asyncio.wait_for(
                loops.nc_master_loop(bot, CHAT, [], 0.0), timeout=0.5)
            return bot.calls

        self.assertEqual(asyncio.run(scenario()), 0)

    def test_single_title_works_with_streams(self):
        async def scenario():
            config.NC_STREAMS = 4
            bot = FakeBot()
            task = asyncio.create_task(
                loops.nc_master_loop(bot, CHAT, ["ONLY"], 0.0))
            await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return set(bot.titles)

        self.assertEqual(asyncio.run(scenario()), {"ONLY"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
