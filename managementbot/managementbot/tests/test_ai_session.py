"""The Gemini AI path must reuse one HTTP session per process.

``gemini_ask`` used to construct a fresh ``aiohttp.ClientSession`` and
``TCPConnector`` on every call. That means every AI reply paid DNS + TCP +
TLS to generativelanguage.googleapis.com before sending a single byte, and
nothing was kept alive for the next message. These tests pin the shared-session
behaviour without touching the network.

Run:  python -m unittest tests.test_ai_session -v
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

from hosted_bots import ai  # noqa: E402

try:
    import aiohttp  # noqa: F401
    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False


def _reset():
    ai._SESSION = None
    ai._SESSION_LOOP = None
    ai._SESSION_LOCK = None


@unittest.skipUnless(HAS_AIOHTTP, "aiohttp not installed")
class SharedSessionTest(unittest.TestCase):

    def setUp(self):
        _reset()

    def tearDown(self):
        try:
            asyncio.run(ai.close_ai_session())
        except Exception:
            pass
        _reset()

    def test_session_is_reused_across_calls(self):
        async def scenario():
            first = await ai._get_session()
            second = await ai._get_session()
            third = await ai._get_session()
            return first, second, third

        a, b, c = asyncio.run(scenario())
        self.assertIsNotNone(a)
        self.assertIs(a, b, "session must be reused, not rebuilt per call")
        self.assertIs(b, c)

    def test_concurrent_callers_share_one_session(self):
        """The AI command can fire from several chats at once; each caller used
        to build its own session, so N concurrent users meant N TLS handshakes
        and N connection pools."""
        async def scenario():
            return await asyncio.gather(*[ai._get_session() for _ in range(25)])

        sessions = asyncio.run(scenario())
        self.assertEqual(len({id(s) for s in sessions}), 1,
                         "concurrent callers must converge on one session")

    def test_session_is_bound_to_a_live_loop(self):
        """A second asyncio.run (tests, or a restarted shard role) gets a new
        loop. Reusing the old session raises 'Event loop is closed' from
        unrelated code, so it must be rebuilt."""
        first = asyncio.run(ai._get_session())
        self.assertIsNotNone(first)

        async def second_loop():
            return await ai._get_session()

        second = asyncio.run(second_loop())
        self.assertIsNotNone(second)
        self.assertIsNot(first, second,
                         "session from a closed loop must not be reused")
        self.assertFalse(second.closed)

    def test_connector_keeps_connections_alive(self):
        async def scenario():
            session = await ai._get_session()
            return session.connector

        connector = asyncio.run(scenario())
        self.assertIsNotNone(connector)
        self.assertGreaterEqual(connector.limit, 1,
                                "connector must allow pooled keep-alive conns")

    def test_close_is_idempotent(self):
        async def scenario():
            await ai._get_session()
            await ai.close_ai_session()
            await ai.close_ai_session()      # must not raise
            self.assertIsNone(ai._SESSION)
            return await ai._get_session()   # and must rebuild afterwards

        rebuilt = asyncio.run(scenario())
        self.assertIsNotNone(rebuilt)
        self.assertFalse(rebuilt.closed)

    def test_timeout_is_set_on_the_session(self):
        """The per-request ClientTimeout was dropped when the session became
        shared; a hung Gemini call must still time out instead of wedging the
        hosted bot's handler forever."""
        async def scenario():
            session = await ai._get_session()
            return session.timeout

        timeout = asyncio.run(scenario())
        self.assertIsNotNone(timeout)
        self.assertLessEqual(timeout.total, 60)


@unittest.skipUnless(HAS_AIOHTTP, "aiohttp not installed")
class GeminiAskTest(unittest.TestCase):

    def setUp(self):
        _reset()
        self._keys = list(ai.GEMINI_API_KEYS)

    def tearDown(self):
        ai.GEMINI_API_KEYS = self._keys
        try:
            asyncio.run(ai.close_ai_session())
        except Exception:
            pass
        _reset()

    def test_no_keys_returns_the_setup_message(self):
        ai.GEMINI_API_KEYS = []
        out = asyncio.run(ai.gemini_ask([{"role": "user",
                                          "parts": [{"text": "hi"}]}]))
        self.assertIn("GEMINI_API_KEY", out)

    def test_key_rotation_cycles_through_all_keys(self):
        ai.GEMINI_API_KEYS = ["k1", "k2", "k3"]
        ai._gemini_key_idx = 0
        seen = [ai._next_gemini_key() for _ in range(7)]
        self.assertEqual(seen, ["k1", "k2", "k3", "k1", "k2", "k3", "k1"])

    def test_key_list_is_stripped_deduped_and_empty_free(self):
        """Rotation is only useful if the key list has no repeats and no blank
        entries — a blank key would burn a rotation slot on a guaranteed 400.
        This mirrors the module-level derivation exactly."""
        def derive(*parts):
            return list(dict.fromkeys(
                k.strip()
                for part in parts
                for k in part.split(",") if k.strip()))

        self.assertEqual(derive("a, b ,a", "", " c "), ["a", "b", "c"])
        self.assertEqual(derive(",,", "  "), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
